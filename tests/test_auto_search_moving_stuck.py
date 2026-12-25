"""离线回放主线/活动自律寻敌移动卡死恢复与模拟器重启兜底。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import module.config.server as server

server.server = 'cn'

from alas import AzurLaneAutoScript
from module.base.timer import Timer
from module.campaign.campaign_base import CampaignBase
from module.combat.assets import BATTLE_STATUS_S, EXP_INFO_S
from module.exception import CampaignEnd, GameStuckError
from module.handler.assets import (
    AUTO_SEARCH_MAP_OPTION_OFF, AUTO_SEARCH_MAP_OPTION_ON, AUTO_SEARCH_MENU_EXIT,
)
from module.map.assets import FLEET_NUM_1
from tests.test_auto_search_defeat import ScreenReplay, screen


class AutoSearchMovingStuckTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('module.combat.auto_search_combat.logger'))
        self.enterContext(patch('module.combat.combat.logger'))
        self.enterContext(patch('module.campaign.campaign_base.logger'))

    def make_replay(self, frames, event='campaign_main', step=1.0):
        replay = ScreenReplay(frames)
        orig_screenshot = replay.screenshot

        def stepped_screenshot():
            # ScreenReplay 默认每帧推进 1 秒，此处允许模拟卡顿慢帧场景。
            replay.time += step - 1.0
            orig_screenshot()

        replay.device.screenshot.side_effect = stepped_screenshot
        campaign = replay.make_campaign(CampaignBase)
        campaign.config.Campaign_Event = event
        campaign.fleet_show_index = 1
        campaign.battle_count = 0
        campaign._map_battle = 6
        campaign.lv_get = Mock()
        campaign.handle_map_cat_attack = Mock(return_value=False)
        campaign.auto_search_watch_oil = Mock(return_value=True)
        campaign.auto_search_watch_coin = Mock(return_value=True)
        campaign.match_template_color = Mock(side_effect=replay.appear)
        self.enterContext(patch('module.base.timer.time', side_effect=lambda: replay.time))
        return replay, campaign

    def test_normal_moving_under_timeout_does_not_toggle(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(25)]
        frames.append(screen('LOADING'))
        replay, campaign = self.make_replay(frames, event='campaign_main')
        campaign.auto_search_moving()
        self.assertEqual([], replay.clicks)

    def test_stuck_on_toggles_off_then_on_and_enters_combat(self):
        for event in ('campaign_main', 'campaign_hard', 'event_20261216_cn'):
            with self.subTest(event=event):
                frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(32)]
                frames += [
                    screen(AUTO_SEARCH_MAP_OPTION_OFF, FLEET_NUM_1),
                    screen(AUTO_SEARCH_MAP_OPTION_OFF, FLEET_NUM_1),
                    screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1),
                    screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1),
                    screen('LOADING'),
                ]
                replay, campaign = self.make_replay(frames, event=event)
                campaign.auto_search_moving()
                self.assertEqual(
                    [AUTO_SEARCH_MAP_OPTION_ON.name, AUTO_SEARCH_MAP_OPTION_OFF.name],
                    replay.clicks,
                )

    def test_entering_combat_resets_timer_for_next_battle(self):
        battle1_frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(25)]
        battle1_frames += [
            screen('COMBAT'), screen('COMBAT'),
            screen(BATTLE_STATUS_S), screen(EXP_INFO_S),
            screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1),
        ]
        replay, campaign = self.make_replay(battle1_frames, event='campaign_main')
        campaign.auto_search_execute_a_battle()
        self.assertNotIn(AUTO_SEARCH_MAP_OPTION_ON.name, replay.clicks)

        battle2_frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(25)]
        battle2_frames.append(screen('LOADING'))
        replay.load(battle2_frames)
        campaign.auto_search_moving()
        self.assertNotIn(AUTO_SEARCH_MAP_OPTION_ON.name, replay.clicks)

    def test_story_skip_resets_moving_timer(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(45)]
        frames.append(screen('LOADING'))
        replay, campaign = self.make_replay(frames, event='event_20261216_cn')
        # 第 20 帧触发剧情跳过后，30 秒超时应从该帧重新开始计时。
        campaign.handle_story_skip = Mock(side_effect=lambda: replay.index == 20)
        campaign.auto_search_moving()
        self.assertEqual([], replay.clicks)

    def test_still_stuck_after_toggle_requests_emulator_restart(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(32)]
        frames += [
            screen(AUTO_SEARCH_MAP_OPTION_OFF, FLEET_NUM_1),
            screen(AUTO_SEARCH_MAP_OPTION_OFF, FLEET_NUM_1),
        ]
        frames += [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(35)]
        replay, campaign = self.make_replay(frames, event='campaign_main')
        with self.assertRaises(GameStuckError) as caught:
            campaign.auto_search_moving()
        self.assertTrue(caught.exception.restart_emulator)
        self.assertEqual(
            [AUTO_SEARCH_MAP_OPTION_ON.name, AUTO_SEARCH_MAP_OPTION_OFF.name],
            replay.clicks,
        )

    def test_unresponsive_stop_click_requests_emulator_restart_even_on_slow_frames(self):
        # 每帧 4 秒（大于 3 秒点击冷却），验证关闭超时不会被重复点击饿死。
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(20)]
        replay, campaign = self.make_replay(frames, event='campaign_main', step=4.0)
        with self.assertRaises(GameStuckError) as caught:
            campaign.auto_search_moving()
        self.assertTrue(caught.exception.restart_emulator)
        self.assertIn(AUTO_SEARCH_MAP_OPTION_ON.name, replay.clicks)
        self.assertNotIn(AUTO_SEARCH_MAP_OPTION_OFF.name, replay.clicks)

    def test_unresponsive_restart_click_requests_emulator_restart(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(32)]
        frames += [screen(AUTO_SEARCH_MAP_OPTION_OFF, FLEET_NUM_1) for _ in range(20)]
        replay, campaign = self.make_replay(frames, event='event_20261216_cn')
        with self.assertRaises(GameStuckError) as caught:
            campaign.auto_search_moving()
        self.assertTrue(caught.exception.restart_emulator)
        self.assertIn(AUTO_SEARCH_MAP_OPTION_ON.name, replay.clicks)
        self.assertIn(AUTO_SEARCH_MAP_OPTION_OFF.name, replay.clicks)

    def test_stuck_off_without_entering_combat_requests_emulator_restart(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_OFF, FLEET_NUM_1) for _ in range(50)]
        replay, campaign = self.make_replay(frames, event='campaign_main')
        with self.assertRaises(GameStuckError) as caught:
            campaign.auto_search_moving()
        self.assertTrue(caught.exception.restart_emulator)
        self.assertNotIn(AUTO_SEARCH_MAP_OPTION_ON.name, replay.clicks)

    def test_non_main_or_event_campaign_does_not_activate(self):
        for event in ('war_archives_20251023_cn', 'campaign_sos', ''):
            with self.subTest(event=event):
                frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(45)]
                frames.append(screen('LOADING'))
                replay, campaign = self.make_replay(frames, event=event)
                campaign.auto_search_moving()
                self.assertEqual([], replay.clicks)

    def test_multiple_sorties_stop_requested_does_not_activate(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(45)]
        frames.append(screen(AUTO_SEARCH_MENU_EXIT))
        replay, campaign = self.make_replay(frames, event='campaign_main')
        campaign._multiple_sorties_stop_requested = True
        campaign.handle_multiple_sorties_stop = Mock(return_value=False)
        with self.assertRaises(CampaignEnd):
            campaign.auto_search_moving()
        self.assertEqual([], replay.clicks)

    def test_restart_resume_guard_preserves_existing_recovery_policy(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(45)]
        frames.append(screen('LOADING'))
        replay, campaign = self.make_replay(frames, event='campaign_main')
        campaign._restart_resume_guard = True
        campaign._restart_resume_timer = Timer(60, count=120).start()
        campaign._restart_resume_click_timer = Timer(2).start()
        campaign.auto_search_moving()
        self.assertEqual([], replay.clicks)

    def test_end_condition_on_timeout_frame_exits_without_toggling(self):
        frames = [screen(AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1) for _ in range(31)]
        frames.append(screen('LOADING', AUTO_SEARCH_MAP_OPTION_ON, FLEET_NUM_1))
        replay, campaign = self.make_replay(frames, event='campaign_main')
        campaign.auto_search_moving()
        self.assertEqual([], replay.clicks)


class SchedulerEmulatorRestartOnStuckTests(unittest.TestCase):
    def make_script(self, handle_error=True, stuck_restart=False, threshold=3):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'test'
        script._channel_float_done = True
        script.consecutive_game_stuck = 0
        script.__dict__['device'] = Mock(package='com.bilibili.azurlane')
        script.__dict__['config'] = SimpleNamespace(
            Error_HandleError=handle_error,
            Error_StrictRestart=False,
            Error_GameStuckRestart=stuck_restart,
            Error_GameStuckThreshold=threshold,
            Error_LowPushMode=False,
            Error_OnePushConfig='',
            task_call=Mock(),
            cross_get=Mock(return_value=False),
        )
        script.save_error_log = Mock()
        script._check_sensitive_exit = Mock()
        script._restart_emulator_for_task = Mock(return_value=True)
        return script

    def test_restart_emulator_flag_restarts_immediately_without_stuck_threshold(self):
        script = self.make_script(stuck_restart=False, threshold=3)
        script.__dict__['main'] = Mock(
            side_effect=GameStuckError('自律卡死', restart_emulator=True)
        )
        with (
            patch('alas.logger.error_context'),
            patch('alas.handle_notify'),
            patch('alas.notify_webui'),
        ):
            result = script.run('main', skip_first_screenshot=True)

        self.assertEqual('recoverable', result)
        script._restart_emulator_for_task.assert_called_once_with('main')
        script.config.task_call.assert_called_once_with('Restart')
        script.device.sleep.assert_not_called()

    def test_plain_game_stuck_keeps_existing_game_restart_behavior(self):
        script = self.make_script(stuck_restart=False, threshold=3)
        script.__dict__['main'] = Mock(side_effect=GameStuckError('普通卡死'))
        with (
            patch('alas.logger.error_context'),
            patch('alas.handle_notify'),
            patch('alas.notify_webui'),
        ):
            result = script.run('main', skip_first_screenshot=True)

        self.assertEqual('recoverable', result)
        script._restart_emulator_for_task.assert_not_called()
        script.config.task_call.assert_called_once_with('Restart')
        script.device.sleep.assert_called_once_with(10)

    def test_restart_emulator_flag_still_respects_handle_error_disabled(self):
        script = self.make_script(handle_error=False)
        script.__dict__['main'] = Mock(
            side_effect=GameStuckError('自律卡死', restart_emulator=True)
        )
        with (
            patch('alas.logger.error_context'),
            patch('alas.handle_notify'),
            patch('alas.notify_webui'),
            patch('alas.mark_policy_stop'),
            self.assertRaises(SystemExit),
        ):
            script.run('main', skip_first_screenshot=True)

        script._restart_emulator_for_task.assert_not_called()
        script.config.task_call.assert_not_called()

    def test_failed_emulator_restart_falls_back_to_game_restart_once(self):
        script = self.make_script(stuck_restart=True, threshold=1)
        script._restart_emulator_for_task.return_value = False
        script.__dict__['main'] = Mock(
            side_effect=GameStuckError('自律卡死', restart_emulator=True)
        )
        with (
            patch('alas.logger.error_context'),
            patch('alas.handle_notify'),
            patch('alas.notify_webui'),
        ):
            result = script.run('main', skip_first_screenshot=True)

        self.assertEqual('recoverable', result)
        script._restart_emulator_for_task.assert_called_once_with('main')
        script.config.task_call.assert_called_once_with('Restart')
        script.device.sleep.assert_called_once_with(10)


if __name__ == '__main__':
    unittest.main()
