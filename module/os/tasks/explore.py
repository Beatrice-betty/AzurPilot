"""
大世界每月开荒模块。

执行大世界海域的全面探索，自动遍历并清理未完成的海域区域。
探索期间会延迟其他大世界任务（隐秘、深渊、要塞等）以避免冲突。
记录探索失败的海域 ID，支持从上次中断的位置继续探索。

Classes:
    OpsiExplore: 每月开荒处理器，继承 OSMap。
"""

from module.config.utils import DEFAULT_TIME, get_os_next_reset, get_os_reset_cycle, is_os_reset_cycle
from module.exception import GameStuckError, ScriptError
from module.logger import logger
from module.os.explore_revisit import ExploreRevisits, route_progress
from module.os.globe_operation import OSExploreError
from module.os.map import OSMap


class OpsiExplore(OSMap):
    def _os_explore_end(self, skipped=(), progress='已完成百分之100.00'):
        """保存开荒完成状态，并唤起已启用的独立补扫任务。"""
        reset = get_os_reset_cycle()
        state = self.config.OpsiExplore_MeowfficerCleanupState
        if isinstance(state, dict) and not is_os_reset_cycle(state.get('reset'), reset):
            raise GameStuckError('开荒期间跨月，停止本轮收尾，下次重新开荒')
        month = dict(reset=reset, phase='done')
        if skipped:
            month['skipped'] = list(skipped)
            logger.warning(f'每月开荒路线已结束，本月跳过海域 {list(skipped)}')
        else:
            logger.info('每月开荒已完成，延迟到下次重置')
        with self.config.multi_set():
            self.config.OpsiExplore_LastZone = 0
            self.config.OpsiExplore_MeowfficerCleanupState = month
            self.config.OpsiExplore_ExploreProgress = progress
            self.config.OpsiExplore_SpecialRadar = False
            self.config.task_delay(target=get_os_next_reset())
            self.config.task_call('OpsiExploreCleanup', force_call=False)
            self.config.task_call('OpsiDaily', force_call=False)
            self.config.task_call('OpsiShop', force_call=False)
        self.config.task_stop()

    def _os_explore_task_delay(self):
        """在大世界探索期间延迟其他大世界任务。"""
        logger.info('每月开荒运行中，延迟其他大世界任务')
        with self.config.multi_set():
            next_run = self.config.Scheduler_NextRun
            delay_tasks = ['OpsiObscure', 'OpsiAbyssal', 'OpsiArchive', 'OpsiStronghold', 'OpsiMeowfficerFarming',
                         'OpsiMonthBoss', 'OpsiShop', 'OpsiScheduling']
            can_hazard1_leveling = (
                self.config.OpsiExplore_AllowHazard1Leveling and
                self.name_to_zone(self.config.OpsiExplore_LastZone).zone_id not in [0, 44, 24]
            )
            if not can_hazard1_leveling:
                delay_tasks.append('OpsiHazard1Leveling')
            for task in delay_tasks:
                keys = f'{task}.Scheduler.NextRun'
                current = self.config.cross_get(keys=keys, default=DEFAULT_TIME)
                if current < next_run:
                    logger.info(f'[大世界-探索] 延迟任务 `{task}` 到 {next_run}')
                    self.config.cross_set(keys=keys, value=next_run)

    def _os_explore(self):
        """月初探索所有危险海域区域。

        按配置顺序逐一前往各海域，已完成安全海域的区域会自动跳过。
        未压制的海域在本月主路线结束后回访一次。

        Pages:
            in: page_os, 大世界地图
            out: page_os, 大世界地图
        """

        logger.hr('大世界-每月开荒', level=1)
        full_order = [int(f.strip(' \t\r\n')) for f in self.config.OS_EXPLORE_FILTER.split('>')]
        total_zones = len(full_order)
        # 转换用户输入
        try:
            last_zone = self.name_to_zone(self.config.OpsiExplore_LastZone).zone_id
        except ScriptError:
            logger.warning(f'[大世界-探索] 无效的 OpsiExplore_LastZone={self.config.OpsiExplore_LastZone}, 重新探索')
            last_zone = 0

        if last_zone and last_zone not in full_order:
            raise ScriptError(f'Invalid last_zone: {last_zone}')
        reset = self.config.OpsiExplore_MeowfficerCleanupState['reset']
        queue = ExploreRevisits(self.config, reset)
        start = full_order.index(last_zone) + 1 if last_zone else 0
        for index, zone in enumerate(full_order[start:], start + 1):
            self.visit_explore_zone(zone, queue, self._clear_monthly_explore_zone)
            if not is_os_reset_cycle(reset, get_os_reset_cycle()):
                raise GameStuckError('开荒期间跨月，停止保存旧路线断点')
            with self.config.multi_set():
                self.config.OpsiExplore_LastZone = zone
                self.config.OpsiExplore_ExploreProgress = route_progress(full_order[:index], total_zones, queue.zones)
            self.config.check_task_switch()

        for zone in queue.pending:
            logger.hr(f'每月开荒回访 {zone}', level=1)
            self.visit_explore_zone(zone, queue, self._clear_monthly_explore_zone, revisit=True)
            self.config.check_task_switch()
        self._os_explore_end(queue.zones, route_progress(full_order, total_zones, queue.zones))

    def _clear_monthly_explore_zone(self):
        logger.hr(f'大世界-每月开荒 {self.zone.zone_id}', level=1)
        if not self.config.OpsiExplore_SpecialRadar:
            self.tuning_sample_use()
        self.fleet_set(self.config.OpsiFleet_Fleet)
        self.os_order_execute(recon_scan=not self.config.OpsiExplore_SpecialRadar,
                              submarine_call=self.config.OpsiFleet_Submarine)
        self._os_explore_task_delay()
        self.run_explore_auto_search()
        self.handle_after_auto_search()

    def os_explore(self):
        """执行大世界每月开荒任务主流程。

        循环执行开荒逻辑，若遇到探索异常则返回母港重新尝试；
        连续失败时抛出异常提示检查未完成事件。

        Raises:
            GameStuckError: 开荒重试失败且无法解锁目标海域时抛出。
        """
        state = self.config.OpsiExplore_MeowfficerCleanupState
        reset = get_os_reset_cycle()
        if isinstance(state, dict) and not is_os_reset_cycle(state.get('reset'), reset):
            with self.config.multi_set():
                self.config.OpsiExplore_LastZone = 0
                self.config.OpsiExplore_ExploreProgress = '已完成百分之0.00'
                self.config.OpsiExplore_MeowfficerCleanupState = None
            state = None
        if not isinstance(state, dict):
            self.config.OpsiExplore_MeowfficerCleanupState = {'reset': reset, 'phase': 'explore'}
        for _ in range(2):
            try:
                self._os_explore()
            except OSExploreError:
                logger.info('返回 NY，重新执行每月开荒')
                self.config.OpsiExplore_LastZone = 0
                self.globe_goto(0)

        raise GameStuckError('每月开荒导航重试后仍未能进入目标区域')
