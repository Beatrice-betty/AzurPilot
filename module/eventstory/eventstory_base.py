import cv2
import numpy as np

from module.base.decorator import cached_property
from module.base.timer import Timer
from module.base.utils import (
    area_offset,
    color_similar,
    crop,
    get_color,
    lower_template_match_similarity,
    rgb2gray,
    rgb2luma,
)
from module.campaign.campaign_ui import CampaignUI
from module.combat.combat import Combat
from module.eventstory.assets import *
from module.handler.login import LoginHandler
from module.logger import logger
from module.ui.page import page_event, page_sp


class EventStoryBase(CampaignUI, Combat, LoginHandler):
    @cached_property
    def story_page(self):
        event = self.config.cross_get('Event.Campaign.Event', '')
        capsule = self.get_capsule_event(event)
        if capsule:
            return capsule.selected_event[1]
        if event in ['event_20251023_cn', 'event_20261022_cn']:
            return page_sp
        return page_event

    def ui_goto_event_story(self):
        """
        Returns:
            str: 'finish', 'story', 'unknown'
        """
        self.ui_ensure(self.story_page)
        self.campaign_ensure_mode_20241219('story')

        state = 'unknown'
        for _ in range(3):
            # wait any story state
            timeout = Timer(2, count=6).start()
            for _ in self.loop():
                state = self.get_event_story_state()
                logger.attr('EventStoryState', state)
                if state != 'unknown':
                    break
                if timeout.reached():
                    logger.warning('Wait EventStoryState timeout')
                    break
            if state == 'unknown':
                # Story page get swiped, can't find story entrance
                # Reset mode to reset swipe
                self.campaign_ensure_mode_20241219('combat')
                self.campaign_ensure_mode_20241219('story')
                continue
            else:
                break

        return state

    @cached_property
    def is_event_20250724(self):
        return self.config.Campaign_Event in ['event_20250724_cn', 'event_20221124_cn']

    def get_event_20250724_button(self):
        """
        Returns:
            Button | None:
        """
        if not self.is_event_20250724:
            return None
        area = (0, 72, 1280, 560)
        image = self.image_crop(area, copy=False)
        image = rgb2gray(image)
        sim, button = TEMPLATE_ALCHEMIST_STORY.match_result(image)
        if sim >= 0.85:
            button = button.move(area[:2])
            # move down to click the text
            button = button.move((0, 44))
            return button
        sim, button = TEMPLATE_ALCHEMIST_BATTLE.match_result(image)
        if sim >= 0.85:
            button = button.move(area[:2])
            # move down to click the text
            button = button.move((0, 44))
            return button
        return None

    def handle_event_20250724(self, interval=2):
        """
        In Alchemist collab 2, story button just appear everywhere

        Returns:
            bool: If clicked
        """
        if not self.is_event_20250724:
            return False
        interval = self.get_interval_timer(TEMPLATE_ALCHEMIST_STORY, interval=interval)
        if not interval.reached():
            return False
        button = self.get_event_20250724_button()
        if button:
            self.device.click(button)
            interval.reset()
            return True
        else:
            return False

    @cached_property
    def is_event_20250814(self):
        return self.config.Campaign_Event in ['event_20250814_cn']

    def handle_event_20250814(self):
        """
        Secrets of the Abyss (event_20250814_cn)
        popup after all story finished

        Returns:
            bool: If clicked
        """
        if self.appear_then_click(POPUP_RPG_STATUS, offset=(20, 20), interval=3):
            return True
        return False

    def match_event_story_node(self, button, offset=(20, 20), interval=0, similarity=0.85, threshold=30):
        """
        在搜索区域内枚举全部满足亮度模板相似度的候选节点，并按颜色筛选未完成节点。

        活动剧情存在上下双分支布局（同列上方为已完成金色节点、下方为未完成白色节点）。
        普通 `appear()` 仅做 TM_CCOEFF_NORMED 模板匹配，对线性缩放不敏感，会把金色节点误判为未完成；
        普通 `match_template_color()` 仅校验亮度最高分单个候选，上支金色分高于下支白色时会漏检下支。
        此处按相似度由高到低依次抑制已检候选并校验颜色，避免误点已完成节点或漏检未完成分支。
        """
        button = self.ensure_button(button)
        self.device.stuck_record_add(button)

        if interval:
            if button.name in self.interval_timer:
                if self.interval_timer[button.name].limit != interval:
                    self.interval_timer[button.name] = Timer(interval)
            else:
                self.interval_timer[button.name] = Timer(interval)
            if not self.interval_timer[button.name].reached():
                return False

        sim_threshold = lower_template_match_similarity(similarity)
        button.ensure_template()
        button.ensure_luma_template()

        if isinstance(offset, tuple):
            if len(offset) == 2:
                offset_arr = np.array((-offset[0], -offset[1], offset[0], offset[1]))
            else:
                offset_arr = np.array(offset)
        else:
            offset_arr = np.array((-3, -offset, 3, offset))

        image_crop = crop(self.device.image, offset_arr + button.area, copy=False)
        image_luma = rgb2luma(image_crop)
        templates = button.image_luma if button.is_gif else (button.image_luma,)

        matched = False
        for template in templates:
            res = cv2.matchTemplate(template, image_luma, cv2.TM_CCOEFF_NORMED)
            h, w = template.shape[:2]
            suppress_x = max(1, w // 2)
            suppress_y = max(1, h // 2)
            while True:
                _, sim, _, point = cv2.minMaxLoc(res)
                if sim <= sim_threshold:
                    break
                diff = offset_arr[:2] + np.array(point)
                area = area_offset(button.area, offset=diff)
                color = get_color(self.device.image, area)
                if color_similar(color1=color, color2=button.color, threshold=threshold):
                    button._button_offset = area_offset(button._button, offset=diff)
                    matched = True
                    break
                px, py = point
                x1 = max(0, px - suppress_x)
                y1 = max(0, py - suppress_y)
                x2 = min(res.shape[1], px + suppress_x + 1)
                y2 = min(res.shape[0], py + suppress_y + 1)
                res[y1:y2, x1:x2] = -1.0
            if matched:
                break

        if matched and interval:
            self.interval_timer[button.name].reset()

        return matched

    def click_event_story_node(self, button, offset=(20, 20), interval=0, similarity=0.85, threshold=30):
        """
        匹配并点击未完成的活动剧情/战斗节点。
        """
        if self.match_event_story_node(
            button, offset=offset, interval=interval, similarity=similarity, threshold=threshold
        ):
            self.device.click(button)
            return True
        return False

    def handle_event_story(self, interval=2):
        if self.handle_event_20250724():
            return True
        if self.handle_event_20250814():
            return True
        return False

    def event_story(self, skip_first_screenshot=True):
        """
        Args:
            skip_first_screenshot:

        Returns:
            str: 'battle' or 'finish'
        """
        logger.hr('Event story', level=1)
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # End
            if self.is_combat_executing() or self.is_combat_loading():
                logger.info('run_story end at battle')
                return 'battle'
            if self.match_template_color(STORY_FINISHED, offset=(20, 20), interval=3):
                logger.info('run_story end at STORY_FINISHED')
                return 'finish'
            if self.appear(REWARD_GOT, offset=(50, 30)):
                logger.info('run_story end at REWARD_GOT')
                return 'finish'

            # Story skip
            if self.handle_story_skip():
                self.interval_clear([STORY_MIDDLE, BATTLE_MIDDLE])
                continue
            if self.handle_get_items():
                continue

            # Clicks
            if self.click_event_story_node(STORY_FIRST, offset=(20, 20), interval=3):
                self.story_skip_interval_clear()
                self.popup_interval_clear()
                self.device.click_record_clear()
                continue
            if self.match_template_color(STORY_LAST, offset=(20, 20), interval=3):
                self.device.click(STORY_LAST)
                self.story_skip_interval_clear()
                self.popup_interval_clear()
                self.device.click_record_clear()
                continue
            if self.click_event_story_node(STORY_MIDDLE, offset=(20, 200), interval=3):
                self.story_skip_interval_clear()
                self.popup_interval_clear()
                self.device.click_record_clear()
                continue
            if self.click_event_story_node(BATTLE_MIDDLE, offset=(20, 200), interval=3):
                self.story_skip_interval_clear()
                self.popup_interval_clear()
                self.device.click_record_clear()
                continue
            if self.handle_event_story():
                self.story_skip_interval_clear()
                self.popup_interval_clear()
                self.device.click_record_clear()
                continue

    @cached_property
    def allow_event_battle_kill_game(self):
        """
        Stories are not considered finished if game killed during battle
        """
        if self.config.Campaign_Event in [
            'event_20260908_cn',
        ]:
            return False
        return True

    def combat_expected_end(self):
        if self.ui_page_appear(page_event):
            return True
        if self.ui_page_appear(page_sp):
            return True
        return False

    def run_event_story(self):
        """
        Loop until event story finished
        Handle story battles
        """
        while 1:
            state = self.ui_goto_event_story()
            if state == 'finish':
                break
            result = self.event_story()
            if result == 'battle':
                logger.hr('Event Story Battle', level=2)
                if self.allow_event_battle_kill_game:
                    # Kill game is considered cleared battles
                    # It's much faster than waiting event battles
                    self.config.override(Error_HandleError=True)
                    self.app_stop()
                    self.app_start()
                    continue
                else:
                    self.combat_status(expected_end=self.combat_expected_end)
                    continue
            if result == 'finish':
                # Run after finished event story, in order to close GET_ITEMS
                logger.hr('Event story finish', level=2)
                self.ui_goto_main()
                self.ui_goto_event_story()

    def get_event_story_state(self):
        """
        Returns:
            str: 'finish', 'story', 'unknown'
        """
        if self.match_template_color(STORY_FINISHED, offset=(20, 20)):
            return 'finish'
        if self.appear(REWARD_GOT, offset=(50, 30)):
            return 'finish'

        if self.click_event_story_node(STORY_FIRST, offset=(20, 20)):
            return 'story'
        if self.match_template_color(STORY_LAST, offset=(20, 20)):
            return 'story'
        if self.click_event_story_node(STORY_MIDDLE, offset=(20, 200)):
            return 'story'
        if self.click_event_story_node(BATTLE_MIDDLE, offset=(20, 200)):
            return 'story'
        if self.get_event_20250724_button():
            return 'story_alchemist'

        return 'unknown'

    def _finish_event_story_schedule(self):
        """
        根据「运行一次后关闭」配置处理活动剧情结束后的调度状态。
        """
        if self.config.EventStory_DisableAfterRun:
            logger.info('[活动剧情] 运行完成，已自动关闭活动剧情任务')
            if 'Scheduler_Enable' in self.config.bound:
                self.config.Scheduler_Enable = False
            else:
                self.config.cross_set('EventStory.Scheduler.Enable', False)
        else:
            self.config.task_delay(server_update=True)

    def run(self):
        event = self.config.cross_get('Event.Campaign.Event', '')
        if event in [
            # event story is in event minigame
            'event_20260226_cn',
        ]:
            logger.info(f'Current event ({event}) does not have event story, stopped')
            self._finish_event_story_schedule()
            return

        if not self.device.app_is_running():
            logger.warning('Game is not running, start it')
            self.app_start()

        self.run_event_story()

        # Scheduler
        self._finish_event_story_schedule()


if __name__ == '__main__':
    self = EventStoryBase('alas')
    self.run()
