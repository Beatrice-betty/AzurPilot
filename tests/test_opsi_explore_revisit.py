"""普通海域开荒的有界重试、月度断点和回访回归测试。"""
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module.config.config import TaskEnd
from module.config.utils import get_os_reset_cycle
from module.exception import CampaignEnd, GameStuckError
from module.os.explore_revisit import ExploreRevisits
from module.os.tasks.explore import OpsiExplore
from module.os.tasks.explore_cleanup import OpsiExploreCleanup
from module.os_handler.assets import AUTO_SEARCH_OS_MAP_OPTION_OFF, AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED


class ExploreRevisitTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(ExploreRevisits, 'directory', self.directory))
        self.config = SimpleNamespace(
            config_name='test', OS_EXPLORE_FILTER='91 > 93', OpsiExplore_LastZone=0,
            OpsiExplore_MeowfficerCleanupState=None, multi_set=nullcontext,
            check_task_switch=Mock(), task_delay=Mock(), task_call=Mock(), task_stop=Mock(side_effect=TaskEnd))
        self.runner = OpsiExplore.__new__(OpsiExplore)
        self.runner.config = self.config
        self.runner.device = Mock()
        self.runner.globe_goto = Mock(side_effect=self.enter)
        self.runner._clear_monthly_explore_zone = Mock()
        self.runner.os_map_goto_globe = Mock()
        self.runner.globe_update = Mock()
        self.runner.globe_focus_to = Mock()
        self.runner.globe_wait_until_zone_pinned = Mock(return_value=True)
        self.runner.zone_has_safe = Mock(return_value=False)
        self.runner.get_zone_pinned_name = Mock(return_value='DANGEROUS')
        self.runner.ensure_no_zone_pinned = Mock()

    def enter(self, zone, *, stop_if_safe, force_enter):
        self.assertTrue(stop_if_safe and force_enter)
        self.runner.zone = self.runner.name_to_zone(zone)
        return zone == 91

    def test_monthly_skips_only_after_route_then_one_failed_revisit(self):
        with self.assertRaises(TaskEnd):
            self.runner.os_explore()
        self.assertEqual([call.args[0] for call in self.runner.globe_goto.call_args_list], [91, 93, 91])
        self.assertEqual(self.config.OpsiExplore_MeowfficerCleanupState['skipped'], [91])
        self.assertEqual(self.config.OpsiExplore_ExploreProgress, '已完成百分之50.00')
        self.assertEqual(self.runner._clear_monthly_explore_zone.call_count, 2)
        queue = ExploreRevisits(self.config, get_os_reset_cycle())
        self.assertEqual(queue.pending, [])
        self.assertEqual(queue.zones[91]['status'], 'skipped')

    def test_monthly_resumes_pending_and_removes_zone_now_safe(self):
        self.config.check_task_switch.side_effect = TaskEnd
        with self.assertRaises(TaskEnd):
            self.runner.os_explore()
        self.assertEqual(self.config.OpsiExplore_LastZone, 91)
        self.assertEqual(ExploreRevisits(self.config, get_os_reset_cycle()).pending, [91])
        self.config.check_task_switch.side_effect = None
        self.runner.zone_has_safe.return_value = True
        with self.assertRaises(TaskEnd):
            self.runner.os_explore()
        self.assertEqual([call.args[0] for call in self.runner.globe_goto.call_args_list], [91, 93, 91])
        self.assertEqual(self.config.OpsiExplore_ExploreProgress, '已完成百分之100.00')
        self.assertEqual(ExploreRevisits(self.config, get_os_reset_cycle()).zones, {})

    def test_unknown_screen_or_unconfirmed_pin_preserves_checkpoint(self):
        for pinned, kind in ((False, 'DANGEROUS'), (True, ''), (True, 'OBSCURE')):
            with self.subTest(pinned=pinned, kind=kind):
                self.runner.globe_wait_until_zone_pinned.return_value = pinned
                self.runner.get_zone_pinned_name.return_value = kind
                with self.assertRaises(GameStuckError):
                    self.runner.os_explore()
                self.assertEqual(self.config.OpsiExplore_LastZone, 0)
                self.assertFalse(ExploreRevisits(self.config, get_os_reset_cycle()).path.exists())

    def test_skip_is_scoped_to_instance_and_reset(self):
        queue = ExploreRevisits(self.config, get_os_reset_cycle())
        queue.record(91, '未压制', False)
        self.assertFalse(ExploreRevisits(SimpleNamespace(config_name='other'), queue.reset).zones)
        self.assertFalse(ExploreRevisits(self.config, '2000-01-01T00:00:00+08:00').zones)

    def test_fourth_enable_attempt_triggers_full_scan_without_a_fourth_click(self):
        seen = []

        def search(*, question, rescan):
            seen.append((question, rescan))
            self.runner._solved_map_event = set()
            for button in (AUTO_SEARCH_OS_MAP_OPTION_OFF, AUTO_SEARCH_OS_MAP_OPTION_OFF_DISABLED) * 2:
                try:
                    self.runner._os_auto_search_enable_click(button)
                except CampaignEnd:
                    return
            self.fail('应在下一次可点击时进入全图扫描')

        self.runner.run_auto_search = search
        self.runner.run_explore_auto_search()
        self.assertEqual(seen, [(False, 'full')])
        self.assertEqual(self.runner.device.click.call_count, 3)
        self.assertIsNone(self.runner._explore_enable_clicks)
        for _ in range(4):
            self.runner._os_auto_search_enable_click(AUTO_SEARCH_OS_MAP_OPTION_OFF)
        self.assertEqual(self.runner.device.click.call_count, 7)

    def test_cleanup_resumes_past_final_skipped_zone(self):
        reset = get_os_reset_cycle()
        self.config.OpsiExploreCleanup_State = dict(reset=reset, order=[93, 91], next=1, attempts=0)
        self.config.cross_get = Mock(return_value=dict(reset=reset, phase='done', skipped=[91]))
        OpsiExploreCleanup._run_explore_cleanup(self.runner)
        self.runner.globe_goto.assert_not_called()
        self.assertEqual(self.config.OpsiExploreCleanup_State['phase'], 'done')
        self.assertEqual(self.config.OpsiExploreCleanup_Progress, '已补扫 1/2，跳过 1')
        self.config.check_task_switch.assert_called_once()
