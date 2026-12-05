"""Daily errands and weekly photography from the island development plan."""

from module.base.timer import Timer
from module.base.utils import crop
from module.config.utils import get_server_next_update
from module.handler.assets import STORY_SKIP, STORY_SKIP_3
from module.island.navigation import IslandNavigation
from module.island_daily_interact.assets import (
    BUSINESS_DELIVERY_AMOMA_INTERACT,
    BUSINESS_DELIVERY_BULAIMEI_INTERACT,
    BUSINESS_DELIVERY_THREE_OPTION_INTERACT,
    BUSINESS_DELIVERY_TWO_OPTION_INTERACT,
    DEVELOPMENT_PLAN_DAILY_TAB,
    DEVELOPMENT_PLAN_DAILY_TAB_CHECK,
    DEVELOPMENT_PLAN_WEEKLY_TAB,
    DEVELOPMENT_PLAN_WEEKLY_TAB_CHECK,
    ISLAND_DEVELOPMENT_PLAN_CHECK,
    ISLAND_PHONE_DEVELOPMENT_PLAN,
    JUU_EXPRESS_AMOMA_INTERACT,
    JUU_EXPRESS_AOBULAIEN_INTERACT,
    JUU_EXPRESS_AOLIPIKE_INTERACT,
    JUU_EXPRESS_LAKENIYA_INTERACT,
    JUU_EXPRESS_LISHA_INTERACT,
    JUU_EXPRESS_LUXI_INTERACT,
    JUU_EXPRESS_MEILI_INTERACT,
    JUU_EXPRESS_PATELI_INTERACT,
    JUU_EXPRESS_QIAOAN_INTERACT,
    PET_CAT_FARM_INTERACT,
    ROUTE_THREE_OPTION_COMPLETE,
    ROUTE_TWO_OPTION_COMPLETE,
    TEMPLATE_BUSINESS_DELIVERY_TASK_ICON,
    TEMPLATE_JUU_EXPRESS_TASK_ICON,
    TEMPLATE_WEEKLY_PHOTO_TASK_ICON,
    WEEKLY_PHOTO_CAMERA,
    WEEKLY_PHOTO_IDLE,
    WEEKLY_PHOTO_TASK_CHECK,
)
from module.logger import logger
from module.ui.page import page_island, page_island_phone
from module.ui_white.assets import BACK_ARROW_WHITE


DEVELOPMENT_PLAN_TASK_LIST_AREA = (179, 124, 280, 690)
MAX_WEEKLY_PHOTO_TASKS = 3

# Both errands visit these NPCs in order. The route ends facing the NPC so
# the dialog-row template is distinguishable from other nearby interactions.
JUU_EXPRESS_STOPS = (
    ('港口的帕特莉', 'port', 'DailyPateli', JUU_EXPRESS_PATELI_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('栖风原野的奥布莱恩', 'mine_forest', 'DailyAobulaien', JUU_EXPRESS_AOBULAIEN_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('晨露农场的梅莉', 'farm', 'DailyMeili', JUU_EXPRESS_MEILI_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('集会岛的莉莎', 'assembly', 'DailyLisha', JUU_EXPRESS_LISHA_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('繁荫农圃的拉科尼娅', 'nursery', 'DailyLakeniya', JUU_EXPRESS_LAKENIYA_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
    ('栖风原野的乔安', 'mine_forest', 'DailyQiaoan', JUU_EXPRESS_QIAOAN_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('晨露农场的奥利匹克', 'farm', 'DailyAolipike', JUU_EXPRESS_AOLIPIKE_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('港口商区的阿莫玛', 'port_business', 'DailyAmoma', JUU_EXPRESS_AMOMA_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
    ('繁荫农圃的露西', 'nursery', 'DailyLuxi', JUU_EXPRESS_LUXI_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
)
BUSINESS_DELIVERY_STOPS = (
    ('港口商区的阿莫玛', 'port_business', 'DailyAmoma', BUSINESS_DELIVERY_AMOMA_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
    ('栖风原野的奥布莱恩', 'mine_forest', 'DailyAobulaien', BUSINESS_DELIVERY_TWO_OPTION_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('集会岛的莉莎', 'assembly', 'DailyLisha', BUSINESS_DELIVERY_TWO_OPTION_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('繁荫农圃的拉科尼娅', 'nursery', 'DailyLakeniya', BUSINESS_DELIVERY_THREE_OPTION_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
    ('繁荫农圃的露西', 'nursery', 'DailyLuxi', BUSINESS_DELIVERY_THREE_OPTION_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
    ('港口的帕特莉', 'port', 'DailyPateli', BUSINESS_DELIVERY_TWO_OPTION_INTERACT, ROUTE_TWO_OPTION_COMPLETE),
    ('啾咖啡餐厅的布莱梅', 'port', 'DailyBulaimei', BUSINESS_DELIVERY_BULAIMEI_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
    ('晨露农场的赫莫', 'farm', 'DailyHemo', BUSINESS_DELIVERY_THREE_OPTION_INTERACT, ROUTE_THREE_OPTION_COMPLETE),
)


class IslandDailyInteract(IslandNavigation):
    """Pet the farm cat, deliver errands, and take weekly photos."""

    def run(self):
        logger.hr('岛屿每日互动', level=1)
        server = self.config.SERVER
        if server not in ('cn', 'en'):
            logger.warning(f'岛屿每日互动缺少 {server} 服识别素材')
            self.config.task_delay(target=get_server_next_update('03:00'))
            return

        self.ui_ensure(page_island)
        completed = self.pet_cat()
        if server == 'cn':
            completed = self.daily_delivery(
                'JUU速运', TEMPLATE_JUU_EXPRESS_TASK_ICON, JUU_EXPRESS_STOPS) and completed
            completed = self.daily_delivery(
                '商区外送服务', TEMPLATE_BUSINESS_DELIVERY_TASK_ICON, BUSINESS_DELIVERY_STOPS) and completed
        else:
            logger.info('国际服缺少速运和商区外送互动素材，本轮执行摸猫及已启用的照相任务')
        if self.config.IslandDailyInteract_WeeklyPhoto:
            completed = self.weekly_photo() and completed

        if completed:
            self.config.task_delay(target=get_server_next_update('03:00'))
        else:
            logger.warning('岛屿每日互动部分失败，60 分钟后重试')
            self.config.task_delay(minute=60)

    def pet_cat(self):
        """Pet the cat if available at the farm.

        Pages:
            out: page_island
        """
        logger.hr('抚摸猫咪', level=2)
        if not self.island_map_goto('farm') or not self.island_walk_route('DailyMorningdewFarm'):
            logger.warning('前往晨露农场摸猫失败')
            return False

        for _ in self.loop(timeout=8, skip_first=False):
            if self.appear_then_click(PET_CAT_FARM_INTERACT, offset=(20, 20), interval=2):
                return self._confirm_interaction()
            if self.handle_island_get_items():
                continue

        # The game hides the cat interaction once its reward has been claimed.
        if self.ui_page_appear(page_island):
            logger.info('抚摸猫咪互动不可用')
            return True
        logger.warning('等待摸猫互动时离开了岛屿场景')
        return False

    def daily_delivery(self, label, task_template, stops):
        """Complete active errands and skip stops that are already done.

        Pages:
            out: page_island or page_island_phone
        """
        logger.hr(label, level=2)
        if not self._open_plan_tab(DEVELOPMENT_PLAN_DAILY_TAB, DEVELOPMENT_PLAN_DAILY_TAB_CHECK):
            return False
        task = self._find_plan_task(task_template)
        if not self._leave_plan():
            return False
        if task is None:
            logger.info(f'{label}任务不可用或已完成')
            return True

        for name, destination, route, interact, complete in stops:
            if not self._deliver_at_stop(name, destination, route, interact, complete):
                return False
        return True

    def _deliver_at_stop(self, name, destination, route, interact, complete):
        logger.hr(name, level=3)
        for _ in range(2):
            if not self.island_map_goto(destination) or not self.island_walk_route(route):
                continue

            # An empty interaction row and a completed row can have the same
            # background color. Match the complete text and icon on each row.
            for _ in self.loop(timeout=8, skip_first=False):
                if self.appear_then_click(interact, offset=(20, 20), interval=2):
                    break
                if self.appear(complete, offset=(20, 20)):
                    return True
                if self.handle_island_get_items():
                    continue
            else:
                continue

            if self._confirm_interaction(complete):
                return True

        logger.warning(f'{name}交付失败')
        return False

    def _confirm_interaction(self, complete=None):
        """Wait for an interaction to finish and dismiss dialogue or rewards."""
        skip_timer = Timer(2)
        ready_timer = Timer(2).start()
        reward_received = False
        self.device.stuck_record_add(STORY_SKIP_3)
        for _ in self.loop(timeout=20, skip_first=False):
            # Island dialogue uses the same menu icon but scene lighting
            # changes its color. Luminance matching preserves the icon shape.
            if STORY_SKIP_3.match_luma(self.device.image, offset=(20, 20), similarity=0.85):
                if skip_timer.reached_and_reset():
                    self.device.click(STORY_SKIP)
                ready_timer.reset()
                continue
            if self.handle_island_get_items():
                reward_received = True
                ready_timer.reset()
                continue
            if complete is not None and self.appear(complete, offset=(20, 20)):
                return True
            if self.ui_page_appear(page_island):
                if reward_received or (complete is None and ready_timer.reached()):
                    return True
            else:
                ready_timer.reset()

        logger.warning('岛屿互动交付结果等待超时')
        return False

    def _open_plan_tab(self, tab, active_tab):
        """Open the mobile development plan and verify its active tab.

        Pages:
            out: Development plan, daily or weekly tab
        """
        self.ui_goto(page_island_phone, get_ship=False)
        for _ in self.loop(timeout=15, skip_first=False):
            if self.appear(ISLAND_DEVELOPMENT_PLAN_CHECK, offset=(20, 20)):
                # Selected and unselected tabs share the same text template.
                if self.appear(active_tab):
                    return True
                if self.appear_then_click(tab, interval=2):
                    continue
            elif self.appear_then_click(ISLAND_PHONE_DEVELOPMENT_PLAN, offset=(20, 20), interval=2):
                continue
            if self.handle_island_get_items():
                continue

        logger.warning(f'进入岛屿开发计划页签失败 {tab.name}')
        if self.appear(ISLAND_DEVELOPMENT_PLAN_CHECK, offset=(20, 20)):
            self._leave_plan()
        return False

    def _find_plan_task(self, template):
        region = crop(self.device.image, DEVELOPMENT_PLAN_TASK_LIST_AREA, copy=False)
        matches = template.match_multi(region, similarity=0.85, threshold=5,
                                       name='DEVELOPMENT_PLAN_TASK_TEMPLATE')
        if matches:
            first = min(matches, key=lambda button: (button.area[1], button.area[0]))
            return first.move(DEVELOPMENT_PLAN_TASK_LIST_AREA[:2])
        return None

    def _leave_plan(self):
        """Return from the development plan to the phone.

        Pages:
            out: page_island_phone
        """
        for _ in self.loop(timeout=8, skip_first=False):
            if self.ui_page_appear(page_island_phone):
                return True
            if self.handle_island_get_items():
                continue
            if self.appear_then_click(BACK_ARROW_WHITE, offset=(20, 20), interval=2):
                continue
        logger.warning('返回岛屿手机页面超时')
        return False

    def weekly_photo(self):
        """Take three photos for each available weekly photo task."""
        logger.hr('每周拍照', level=2)
        # Bound retries if the game leaves the same photo task listed.
        for completed_tasks in range(MAX_WEEKLY_PHOTO_TASKS + 1):
            if not self._open_plan_tab(DEVELOPMENT_PLAN_WEEKLY_TAB, DEVELOPMENT_PLAN_WEEKLY_TAB_CHECK):
                return False
            task = self._find_plan_task(TEMPLATE_WEEKLY_PHOTO_TASK_ICON)
            if task is None:
                return self._leave_plan()
            if completed_tasks == MAX_WEEKLY_PHOTO_TASKS:
                self._leave_plan()
                logger.warning('完成拍照后开发计划仍显示照相任务')
                return False
            if not self._start_photo_task(task):
                self._leave_plan()
                return False

            complete = self._take_weekly_photos()
            if not self._leave_photo_mode() or not complete:
                return False

        return False

    def _start_photo_task(self, task):
        self.device.click(task)
        for _ in self.loop(timeout=8, skip_first=False):
            if self.appear_then_click(WEEKLY_PHOTO_TASK_CHECK, offset=(20, 20), interval=2):
                return True
            if self.handle_island_get_items():
                continue
        logger.warning('未能打开每周照相任务地图')
        return False

    def _take_weekly_photos(self):
        """Confirm each shot when the preview closes and the camera returns."""
        remaining = 3
        shot_pending = False
        preview_dismissed = False
        camera_timer = Timer(2)
        preview_timer = Timer(1)
        for _ in self.loop(timeout=40, skip_first=False):
            if self.handle_island_get_items():
                continue
            if self.ui_page_appear(page_island_phone):
                logger.warning('拍照过程中返回岛屿手机页面')
                return False
            if self.appear(WEEKLY_PHOTO_CAMERA, offset=(20, 20)):
                if preview_dismissed:
                    remaining -= 1
                    preview_dismissed = False
                    shot_pending = False
                    if not remaining:
                        return True
                if camera_timer.reached_and_reset():
                    self.device.click(WEEKLY_PHOTO_CAMERA)
                    shot_pending = True
                continue

            if shot_pending and preview_timer.reached_and_reset():
                self.device.click(WEEKLY_PHOTO_IDLE)
                preview_dismissed = True

        logger.warning(f'每周拍照超时，确认完成 {3 - remaining} 张')
        return False

    def _leave_photo_mode(self):
        """Exit camera mode and wait for the island phone or scene."""
        exit_timer = Timer(2)
        for _ in self.loop(timeout=12, skip_first=False):
            if self.handle_island_get_items():
                continue
            if self.ui_page_appear(page_island_phone):
                return True
            if self.appear(WEEKLY_PHOTO_CAMERA, offset=(20, 20)):
                # The EN Back button has a text label, at the shared arrow location.
                if exit_timer.reached_and_reset():
                    self.device.click(BACK_ARROW_WHITE)
                continue
            if self.ui_page_appear(page_island):
                return True
            if self.appear_then_click(BACK_ARROW_WHITE, offset=(20, 20), interval=2):
                continue
        logger.warning('退出岛屿照相模式超时')
        return False
