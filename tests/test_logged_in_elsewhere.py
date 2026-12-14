import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

from alas import AzurLaneAutoScript
from module.device.device import Device
from module.exception import GameLoggedInElsewhereError
from module.scheduler.runtime import SchedulerRuntime


class TestLoggedInElsewhereDetection(unittest.TestCase):
    def _make_device(self, enabled=True):
        dev = Device.__new__(Device)
        dev.config = SimpleNamespace(
            EmulatorManagement_LoggedInElsewhereEnable=enabled,
            EmulatorManagement_LoggedInElsewhereWaitMinutes=15,
        )
        dev.image = np.zeros((720, 1280, 3), dtype=np.uint8)
        return dev

    def test_keyword_matching_multilingual_and_negative(self):
        self.assertTrue(Device._is_logged_in_elsewhere_text('您在别处登录'))
        self.assertTrue(Device._is_logged_in_elsewhere_text('您 在 别处 登陆'))
        self.assertTrue(Device._is_logged_in_elsewhere_text('您在別處登錄'))
        self.assertTrue(Device._is_logged_in_elsewhere_text('Logged in elsewhere'))
        self.assertTrue(Device._is_logged_in_elsewhere_text('他の端末でログインされました'))
        self.assertTrue(Device._is_logged_in_elsewhere_text('別の場所でログインされました'))

        self.assertFalse(Device._is_logged_in_elsewhere_text(''))
        self.assertFalse(Device._is_logged_in_elsewhere_text('发现紧急委托'))
        self.assertFalse(Device._is_logged_in_elsewhere_text('舰队无法出击'))
        self.assertTrue(Device._is_non_elsewhere_disconnect_text('网络异常'))
        self.assertTrue(Device._is_non_elsewhere_disconnect_text('服务器维护'))
        self.assertTrue(Device._is_non_elsewhere_disconnect_text('连接已断开'))
        self.assertFalse(Device._is_non_elsewhere_disconnect_text('您在别处登录'))

    def test_disabled_skips_detection_and_ocr(self):
        dev = self._make_device(enabled=False)
        dev._ocr_logged_in_elsewhere_text = MagicMock(return_value='您在别处登录')
        with patch('module.device.device.GET_MISSION.match', return_value=True) as mock_match:
            self.assertFalse(dev.handle_logged_in_elsewhere())
            mock_match.assert_not_called()
            dev._ocr_logged_in_elsewhere_text.assert_not_called()

    def test_no_get_mission_skips_ocr(self):
        dev = self._make_device(enabled=True)
        dev._ocr_logged_in_elsewhere_text = MagicMock(return_value='您在别处登录')
        with patch('module.device.device.GET_MISSION.match', return_value=False):
            self.assertFalse(dev.handle_logged_in_elsewhere())
            dev._ocr_logged_in_elsewhere_text.assert_not_called()

    def test_popup_with_logged_in_elsewhere_raises(self):
        dev = self._make_device(enabled=True)
        dev._ocr_logged_in_elsewhere_text = MagicMock(return_value='您在别处登录')
        with patch('module.device.device.GET_MISSION.match', return_value=True):
            with self.assertRaises(GameLoggedInElsewhereError):
                dev.handle_logged_in_elsewhere()

    def test_unrelated_popup_does_not_raise_and_throttles(self):
        dev = self._make_device(enabled=True)
        dev._ocr_logged_in_elsewhere_text = MagicMock(return_value='发现紧急委托')
        with patch('module.device.device.GET_MISSION.match', return_value=True):
            self.assertFalse(dev.handle_logged_in_elsewhere())
            # 1 秒内同一非目标弹窗不重复 OCR
            self.assertFalse(dev.handle_logged_in_elsewhere())
            self.assertEqual(dev._ocr_logged_in_elsewhere_text.call_count, 1)

        # 弹窗消失后清空节流计时器，下次出现立即检测
        with patch('module.device.device.GET_MISSION.match', return_value=False):
            self.assertFalse(dev.handle_logged_in_elsewhere())

        dev._ocr_logged_in_elsewhere_text.return_value = '您在别处登录'
        with patch('module.device.device.GET_MISSION.match', return_value=True):
            with self.assertRaises(GameLoggedInElsewhereError):
                dev.handle_logged_in_elsewhere()
            self.assertEqual(dev._ocr_logged_in_elsewhere_text.call_count, 2)

    def test_empty_ocr_on_animation_frame_does_not_throttle_and_defers_get_mission(self):
        dev = self._make_device(enabled=True)
        dev._ocr_logged_in_elsewhere_text = MagicMock(side_effect=['', '您在别处登录'])
        with patch('module.device.device.GET_MISSION.match', return_value=True), \
             patch('module.device.device.LOGIN_SETTINGS_GEAR.match', return_value=False):
            # 弹窗淡入首帧 OCR 为空：不进入 1 秒节流，且延后 GET_MISSION 误点
            self.assertFalse(dev.handle_logged_in_elsewhere())
            self.assertTrue(dev.should_defer_get_mission_click())
            # 下一帧立即重跑 OCR 并识别出别处登录弹窗
            with self.assertRaises(GameLoggedInElsewhereError):
                dev.handle_logged_in_elsewhere()
            self.assertEqual(dev._ocr_logged_in_elsewhere_text.call_count, 2)

    def test_login_settings_gear_fallback_and_guards(self):
        import module.config.server as server
        server.server = 'cn'
        from module.base.utils import load_image
        from module.handler.assets import LOGIN_SETTINGS_GEAR

        gear_img = load_image(LOGIN_SETTINGS_GEAR.file)
        dark_gear_img = (gear_img.astype(np.float32) * 0.5).astype(np.uint8)
        self.assertTrue(LOGIN_SETTINGS_GEAR.match(gear_img, offset=(20, 20)))
        self.assertTrue(LOGIN_SETTINGS_GEAR.match(dark_gear_img, offset=(20, 20)))

        # 1) 启动初期尚未进入游戏内（_logged_in_confirmed=False）：不触发兜底
        dev = self._make_device(enabled=True)
        dev.image = gear_img
        with patch('module.device.device.GET_MISSION.match', return_value=False):
            self.assertFalse(dev.handle_logged_in_elsewhere())

        # 2) 已确认进入游戏内后回到登录页：稳定确认后触发 GameLoggedInElsewhereError
        dev.mark_logged_in()
        with patch('module.device.device.GET_MISSION.match', return_value=False):
            self.assertFalse(dev.handle_logged_in_elsewhere())
            timer = dev._logged_in_elsewhere_login_screen_timer
            timer.limit = 0
            timer.count = 0
            with self.assertRaises(GameLoggedInElsewhereError):
                dev.handle_logged_in_elsewhere()

        # 3) 主动登录流程（suppress_login_screen_elsewhere_check）内不误判登录页齿轮
        dev2 = self._make_device(enabled=True)
        dev2.image = gear_img
        dev2.mark_logged_in()
        with dev2.suppress_login_screen_elsewhere_check():
            with patch('module.device.device.GET_MISSION.match', return_value=False):
                self.assertFalse(dev2.handle_logged_in_elsewhere())
                self.assertFalse(dev2.should_defer_get_mission_click())

        # 4) 已知维护/网络异常断线弹窗后，不把返回登录页误判为别处登录
        dev3 = self._make_device(enabled=True)
        dev3.image = gear_img
        dev3.mark_logged_in()
        dev3._ocr_logged_in_elsewhere_text = MagicMock(return_value='网络异常')
        with patch('module.device.device.GET_MISSION.match', return_value=True):
            self.assertFalse(dev3.handle_logged_in_elsewhere())
        self.assertTrue(dev3.has_non_elsewhere_disconnect())
        with patch('module.device.device.GET_MISSION.match', return_value=False):
            self.assertFalse(dev3.handle_logged_in_elsewhere())


class TestLoggedInElsewhereGuardsAndPropagation(unittest.TestCase):
    def _make_info_handler(self, enabled=True, logged_in=True):
        from module.handler.info_handler import InfoHandler
        handler = InfoHandler.__new__(InfoHandler)
        handler.config = SimpleNamespace(
            EmulatorManagement_LoggedInElsewhereEnable=enabled,
            BUTTON_OFFSET=30,
        )
        handler.interval_timer = {}
        dev = Device.__new__(Device)
        dev.config = handler.config
        dev.image = np.zeros((720, 1280, 3), dtype=np.uint8)
        dev.click = MagicMock()
        dev.app_is_running = MagicMock(return_value=True)
        dev.stuck_record_add = MagicMock()
        if logged_in:
            dev.mark_logged_in()
        handler.device = dev
        handler._hot_fix_check_wait = MagicMock()
        handler._hot_fix_check_wait.reached.return_value = False
        handler._hot_fix_check_wait.started.return_value = False
        return handler, dev

    def test_handle_urgent_commission_rechecks_stale_frame_and_raises(self):
        handler, dev = self._make_info_handler(enabled=True)
        dev._ocr_logged_in_elsewhere_text = MagicMock(return_value='您在别处登录')
        with patch.object(handler, 'appear', side_effect=[False, True]), \
             patch('module.device.device.GET_MISSION.match', return_value=True):
            with self.assertRaises(GameLoggedInElsewhereError):
                handler.handle_urgent_commission()
        dev.click.assert_not_called()

    def test_handle_urgent_commission_defers_on_login_screen_background(self):
        handler, dev = self._make_info_handler(enabled=True)
        dev._ocr_logged_in_elsewhere_text = MagicMock(return_value='')
        with patch.object(handler, 'appear', side_effect=[False, True]), \
             patch('module.device.device.GET_MISSION.match', return_value=True), \
             patch('module.device.device.LOGIN_SETTINGS_GEAR.match', return_value=True):
            self.assertFalse(handler.handle_urgent_commission())
        dev.click.assert_not_called()

    def test_handle_urgent_commission_hotfix_check_raises_on_login_screen(self):
        handler, dev = self._make_info_handler(enabled=True)
        handler._hot_fix_check_wait.started.return_value = True
        handler._hot_fix_check_wait.current_time.return_value = 4.0
        # appear 调用顺序: FLEET_UNAVAILABLE -> False, GET_MISSION -> False, LOGIN_CHECK -> False, LOGIN_SETTINGS_GEAR -> True
        with patch.object(handler, 'appear', side_effect=[False, False, False, True]):
            with self.assertRaises(GameLoggedInElsewhereError):
                handler.handle_urgent_commission()
        handler._hot_fix_check_wait.clear.assert_called()

    def test_run_strategic_search_propagates_logged_in_elsewhere(self):
        from contextlib import nullcontext
        from module.os.map import OSMap

        os_map = OSMap.__new__(OSMap)
        os_map.config = SimpleNamespace(
            task=SimpleNamespace(command='OpsiScheduling'),
            OpsiGeneral_DropRecord=False,
        )
        os_map._auto_search_battle_count = 0
        os_map.handle_ash_beacon_attack = MagicMock()
        drop = MagicMock()
        drop.__enter__.return_value = drop
        drop.__exit__.return_value = False
        os_map.stat = SimpleNamespace(new=MagicMock(return_value=drop))
        os_map.os_auto_search_run = MagicMock(side_effect=GameLoggedInElsewhereError('您在别处登录'))

        with patch('module.os.map.opsi_drop_record', return_value=False):
            with self.assertRaises(GameLoggedInElsewhereError):
                os_map.run_strategic_search()

    def test_ui_additional_blocks_relogin_click_when_already_logged_in(self):
        from module.ui.ui import UI

        ui = UI.__new__(UI)
        ui.config = SimpleNamespace(EmulatorManagement_LoggedInElsewhereEnable=True)
        dev = Device.__new__(Device)
        dev.config = ui.config
        dev.image = np.zeros((720, 1280, 3), dtype=np.uint8)
        dev.mark_logged_in()
        ui.device = dev
        ui.ui_page_os_popups = MagicMock(return_value=False)
        ui.handle_popup_confirm = MagicMock(return_value=False)
        ui.handle_urgent_commission = MagicMock(return_value=False)
        ui.ui_page_main_popups = MagicMock(return_value=False)
        ui.handle_story_skip = MagicMock(return_value=False)
        ui.handle_bilibili_login_record = MagicMock(return_value=False)
        ui.handle_idle_page = MagicMock(return_value=False)
        ui.appear = MagicMock(return_value=False)
        ui.appear_then_click = MagicMock(return_value=False)

        self.assertFalse(ui.ui_additional())
        from module.handler.assets import LOGIN_CHECK
        clicked_buttons = [c.args[0] for c in ui.appear_then_click.call_args_list]
        self.assertNotIn(LOGIN_CHECK, clicked_buttons)


class TestLoggedInElsewhereRuntime(unittest.TestCase):
    def _make_script(self, wait_minutes=20, handle_error=False):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'test_logged_in_elsewhere'
        script.failure_record = {}
        script.is_first_task = True
        script.consecutive_adb_offline = 2
        script.consecutive_game_not_running = 1
        script.consecutive_game_stuck = 0
        script.consecutive_unexpected_error = 0
        script.script_error_count = 0
        script.last_emulator_restart_time = 0.0
        script._channel_float_done = True
        script._logged_in_elsewhere_until = None
        script._storage_statistics_failed = False
        script._campaign_recovery = None
        script._daily_summary_enabled = False
        script.stop_event = None
        script.config = SimpleNamespace(
            Error_HandleError=handle_error,
            Error_TaskRestartLimit=3,
            Error_OnePushConfig='provider: null',
            Scheduler_PushNotification=False,
            EmulatorManagement_LoggedInElsewhereEnable=True,
            EmulatorManagement_LoggedInElsewhereWaitMinutes=wait_minutes,
            EmulatorManagement_ScheduledEmulatorRestart=False,
            task_call=MagicMock(),
            task_delay=MagicMock(),
        )
        device = MagicMock()
        device.emulator_stop = MagicMock()
        device.emulator_start = MagicMock()
        device.release_resource = MagicMock()
        script.__dict__['device'] = device
        script.save_error_log = MagicMock()
        return script, device

    def test_run_catches_logged_in_elsewhere_stops_emulator_and_sets_cooldown(self):
        script, device = self._make_script(wait_minutes=25, handle_error=False)
        script.commission = MagicMock(side_effect=GameLoggedInElsewhereError('您在别处登录'))
        fixed_now = datetime(2026, 12, 3, 15, 0, 0, tzinfo=timezone.utc)

        with patch('alas.current_time', return_value=fixed_now):
            result = script._run('commission', skip_first_screenshot=True)

        self.assertEqual(result, 'logged_in_elsewhere')
        device.emulator_stop.assert_called_once()
        device.release_resource.assert_called_once()
        self.assertNotIn('device', script.__dict__)
        script.save_error_log.assert_not_called()
        script.config.task_call.assert_not_called()
        self.assertEqual(
            script._logged_in_elsewhere_until,
            fixed_now + timedelta(minutes=25),
        )

    def test_wait_cooldown_waits_then_starts_emulator_and_calls_restart(self):
        script, _ = self._make_script(wait_minutes=15)
        del script.__dict__['device']
        start_time = datetime(2026, 12, 3, 15, 0, 0, tzinfo=timezone.utc)
        target_time = start_time + timedelta(minutes=15)
        script._logged_in_elsewhere_until = target_time

        fake_now = [start_time]

        def fake_wait_until(future):
            # 第一次模拟无关配置变更导致 wait_until 提前返回 False，应继续等待
            if fake_now[0] == start_time:
                fake_now[0] = start_time + timedelta(minutes=5)
                return False
            fake_now[0] = target_time + timedelta(seconds=1)
            return True

        script.wait_until = MagicMock(side_effect=fake_wait_until)
        platform_mock = MagicMock()
        config_obj = script.config

        with patch('alas.current_time', side_effect=lambda: fake_now[0]), \
             patch('module.device.platform.Platform', return_value=platform_mock), \
             patch('alas.del_cached_property'):
            # 保持 script.config 在 del_cached_property 被 mock 时仍指向测试配置
            script.config = config_obj
            handled = script._wait_logged_in_elsewhere_cooldown()

        self.assertTrue(handled)
        self.assertEqual(script.wait_until.call_count, 2)
        self.assertIsNone(script._logged_in_elsewhere_until)
        platform_mock.emulator_start.assert_called_once_with(deep=False, failures=0)
        self.assertFalse(script.is_first_task)
        self.assertEqual(script.consecutive_adb_offline, 0)
        self.assertEqual(script.consecutive_game_not_running, 0)
        config_obj.task_call.assert_called_once_with('Restart')

    def test_wait_cooldown_exits_early_when_feature_disabled_during_wait(self):
        script, _ = self._make_script(wait_minutes=30)
        del script.__dict__['device']
        start_time = datetime(2026, 12, 3, 15, 0, 0, tzinfo=timezone.utc)
        script._logged_in_elsewhere_until = start_time + timedelta(minutes=30)

        def disable_on_reload(future):
            script.config.EmulatorManagement_LoggedInElsewhereEnable = False
            return False

        script.wait_until = MagicMock(side_effect=disable_on_reload)
        platform_mock = MagicMock()

        with patch('alas.current_time', return_value=start_time), \
             patch('module.device.platform.Platform', return_value=platform_mock), \
             patch('alas.del_cached_property'):
            handled = script._wait_logged_in_elsewhere_cooldown()

        self.assertTrue(handled)
        self.assertEqual(script.wait_until.call_count, 1)
        platform_mock.emulator_start.assert_called_once_with(deep=False, failures=0)
        script.config.task_call.assert_called_once_with('Restart')

    def test_program_runtime_yields_on_logged_in_elsewhere(self):
        runtime = SchedulerRuntime.__new__(SchedulerRuntime)
        runtime.mode = 'program'
        runtime.invocation = {'task': 'Main'}
        runtime.yield_reason = ''
        runtime.engine = MagicMock()
        runtime.attach = MagicMock()
        runtime.save = MagicMock()
        runtime.script = SimpleNamespace(config=SimpleNamespace(task='Main', bind=MagicMock()))

        runtime.task_finished('Main', 'logged_in_elsewhere')

        runtime.engine.resume.assert_called_once()
        payload = runtime.engine.resume.call_args[0][0]
        self.assertEqual(payload['status'], 'yielded')
        self.assertIn('别处登录', payload['reason'])


if __name__ == '__main__':
    unittest.main()
