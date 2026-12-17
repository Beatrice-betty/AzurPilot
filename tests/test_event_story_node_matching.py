"""验证活动剧情多分支节点的颜色校验与多候选匹配。"""

import unittest
from unittest.mock import Mock

import numpy as np

import module.config.server as server

server.server = 'cn'

from module.config.config import AzurLaneConfig
from module.eventstory.assets import BATTLE_MIDDLE, STORY_FIRST, STORY_MIDDLE
from module.eventstory.eventstory_base import EventStoryBase


class StoryNodeTestConfig(AzurLaneConfig):
    SERVER = 'cn'


def make_gold_patch(template: np.ndarray) -> np.ndarray:
    """将白色未完成节点模板转为与游戏一致的金色已完成节点像素。"""
    gold = template.astype(np.float32).copy()
    # 对应实测金色节点（约 R=194, G=173, B=85 / R=160, G=145, B=73）
    gold[:, :, 0] = np.clip(gold[:, :, 0] * 0.98, 0, 255)
    gold[:, :, 1] = np.clip(gold[:, :, 1] * 0.87, 0, 255)
    gold[:, :, 2] = np.clip(gold[:, :, 2] * 0.43, 0, 255)
    return gold.astype(np.uint8)


def paste_patch(canvas: np.ndarray, patch: np.ndarray, x: int, y: int) -> None:
    h, w = patch.shape[:2]
    canvas[y:y + h, x:x + w] = patch


class EventStoryNodeMatchingTests(unittest.TestCase):
    def setUp(self):
        STORY_FIRST.clear_offset()
        STORY_MIDDLE.clear_offset()
        BATTLE_MIDDLE.clear_offset()
        STORY_FIRST.ensure_template()
        STORY_MIDDLE.ensure_template()
        BATTLE_MIDDLE.ensure_template()

    def make_runner(self, image: np.ndarray) -> EventStoryBase:
        device = Mock(image=image, has_cached_image=True)
        config = StoryNodeTestConfig('template')
        return EventStoryBase(config=config, device=device)

    def test_gold_story_above_white_battle_clicks_battle_not_story(self):
        """复现 EP6-1(金书本) + EP6-2(白双剑)：跳过已完成书本，点击未完成战斗。"""
        canvas = np.zeros((720, 1280, 3), dtype=np.uint8)
        gold_story = make_gold_patch(STORY_MIDDLE.image)
        paste_patch(canvas, gold_story, 501, 169)
        paste_patch(canvas, BATTLE_MIDDLE.image, 499, 516)

        runner = self.make_runner(canvas)
        self.assertEqual(runner.get_event_story_state(), 'story')
        runner.device.click.assert_called_once()
        clicked = runner.device.click.call_args[0][0]
        self.assertEqual(clicked.name, 'BATTLE_MIDDLE')
        self.assertEqual(clicked.button, (499, 516, 530, 545))

    def test_gold_story_above_white_story_still_finds_lower_white_story(self):
        """同列双书本分支上金下白，且上支亮度分更高时，仍能跳过上支命中下支。"""
        canvas = np.zeros((720, 1280, 3), dtype=np.uint8)
        gold_story = make_gold_patch(STORY_MIDDLE.image)
        # 给下支未完成白色节点加入轻微噪声，使其亮度相似度略低于上支金色节点
        rng = np.random.default_rng(42)
        noisy_white = np.clip(
            STORY_MIDDLE.image.astype(np.int16) + rng.integers(-8, 9, size=STORY_MIDDLE.image.shape),
            0,
            255,
        ).astype(np.uint8)
        paste_patch(canvas, gold_story, 501, 169)
        paste_patch(canvas, noisy_white, 501, 516)

        runner = self.make_runner(canvas)
        # 确认单点 match_template_color 在此场景下确实会因最高分点是金色而误判 False
        self.assertFalse(STORY_MIDDLE.match_template_color(canvas, offset=(20, 200)))
        # 修复后的多候选颜色匹配应准确命中下方白色节点
        self.assertEqual(runner.get_event_story_state(), 'story')
        runner.device.click.assert_called_once()
        clicked = runner.device.click.call_args[0][0]
        self.assertEqual(clicked.name, 'STORY_MIDDLE')
        self.assertEqual(clicked.button, (501, 516, 528, 543))

    def test_gold_battle_above_white_battle_finds_lower_white_battle(self):
        """同列双战斗分支上金下白时，跳过上方金色双剑命中下方白色双剑。"""
        canvas = np.zeros((720, 1280, 3), dtype=np.uint8)
        gold_battle = make_gold_patch(BATTLE_MIDDLE.image)
        rng = np.random.default_rng(7)
        noisy_white = np.clip(
            BATTLE_MIDDLE.image.astype(np.int16) + rng.integers(-6, 7, size=BATTLE_MIDDLE.image.shape),
            0,
            255,
        ).astype(np.uint8)
        paste_patch(canvas, gold_battle, 499, 169)
        paste_patch(canvas, noisy_white, 499, 516)

        runner = self.make_runner(canvas)
        self.assertEqual(runner.get_event_story_state(), 'story')
        runner.device.click.assert_called_once()
        clicked = runner.device.click.call_args[0][0]
        self.assertEqual(clicked.name, 'BATTLE_MIDDLE')
        self.assertEqual(clicked.button, (499, 516, 530, 545))

    def test_completed_gold_nodes_are_not_clicked(self):
        """全部为已完成金色节点时，STORY_FIRST / STORY_MIDDLE / BATTLE_MIDDLE 均不误点。"""
        canvas = np.zeros((720, 1280, 3), dtype=np.uint8)
        paste_patch(canvas, make_gold_patch(STORY_FIRST.image), 89, 346)
        paste_patch(canvas, make_gold_patch(STORY_MIDDLE.image), 501, 169)
        paste_patch(canvas, make_gold_patch(BATTLE_MIDDLE.image), 499, 516)

        runner = self.make_runner(canvas)
        self.assertEqual(runner.get_event_story_state(), 'unknown')
        runner.device.click.assert_not_called()

    def test_event_story_loop_clicks_battle_and_respects_interval(self):
        """event_story 主循环中遇到上金书本下白战斗，点击战斗并遵守冷却计时。"""
        canvas = np.zeros((720, 1280, 3), dtype=np.uint8)
        paste_patch(canvas, make_gold_patch(STORY_MIDDLE.image), 501, 169)
        paste_patch(canvas, BATTLE_MIDDLE.image, 499, 516)

        runner = self.make_runner(canvas)
        runner.is_combat_executing = Mock(side_effect=[False, True])
        runner.is_combat_loading = Mock(return_value=False)
        runner.handle_story_skip = Mock(return_value=False)
        runner.handle_get_items = Mock(return_value=False)

        result = runner.event_story(skip_first_screenshot=True)
        self.assertEqual(result, 'battle')
        runner.device.click.assert_called_once()
        clicked = runner.device.click.call_args[0][0]
        self.assertEqual(clicked.name, 'BATTLE_MIDDLE')
        self.assertEqual(clicked.button, (499, 516, 530, 545))
        # 冷却未结束前再次检测返回 False；清理后恢复可匹配
        self.assertFalse(runner.match_event_story_node(BATTLE_MIDDLE, offset=(20, 200), interval=3))
        runner.interval_clear([BATTLE_MIDDLE])
        self.assertTrue(runner.match_event_story_node(BATTLE_MIDDLE, offset=(20, 200), interval=3))


class EventStorySchedulerTests(unittest.TestCase):
    def make_bound_config(self, disable_after_run=True, enable=True, event='event_20261216_cn'):
        from copy import deepcopy
        from module.config.utils import read_file

        config = StoryNodeTestConfig('template')
        config.auto_update = False
        config.data = deepcopy(read_file('config/template.json'))
        config.data['Event']['Campaign']['Event'] = event
        config.data['EventStory']['Scheduler']['Enable'] = enable
        config.data['EventStory']['EventStory']['DisableAfterRun'] = disable_after_run
        config.bind('EventStory')
        return config

    def test_event_story_registered_as_schedulable_event_task(self):
        """验证活动剧情位于 Event 分组且带 Scheduler 与 DisableAfterRun 开关。"""
        from module.config.utils import read_file
        from module.config.task_priority import get_scheduler_tasks, parse_task_priority

        menu = read_file('module/config/argument/menu.json')
        args = read_file('module/config/argument/args.json')
        self.assertIn('EventStory', menu['Event']['tasks'])
        self.assertNotIn('EventStory', menu['Tool']['tasks'])
        self.assertIn('Scheduler', args['EventStory'])
        self.assertEqual(args['EventStory']['Scheduler']['Enable']['value'], False)
        self.assertEqual(args['EventStory']['Scheduler']['Command']['value'], 'EventStory')
        self.assertEqual(args['EventStory']['EventStory']['DisableAfterRun']['value'], True)
        self.assertIn('EventStory', get_scheduler_tasks(args))

        config = StoryNodeTestConfig('template')
        self.assertIn('EventStory', parse_task_priority(config._DEFAULT_SCHEDULER_PRIORITY))

    def test_run_disables_task_when_disable_after_run_enabled(self):
        """开启「运行一次后关闭」时，运行完成后自动将 EventStory.Scheduler.Enable 置为 False。"""
        config = self.make_bound_config(disable_after_run=True, enable=True)
        device = Mock()
        device.app_is_running.return_value = True
        runner = EventStoryBase(config=config, device=device)
        runner.run_event_story = Mock()

        runner.run()

        runner.run_event_story.assert_called_once_with()
        self.assertEqual(config.modified.get('EventStory.Scheduler.Enable'), False)
        self.assertNotIn('EventStory.Scheduler.NextRun', config.modified)

    def test_run_delays_to_server_update_when_disable_after_run_disabled(self):
        """关闭「运行一次后关闭」时，运行完成后保持启用并延后至次日服务器刷新。"""
        config = self.make_bound_config(disable_after_run=False, enable=True)
        config.task_delay = Mock()
        device = Mock()
        device.app_is_running.return_value = True
        runner = EventStoryBase(config=config, device=device)
        runner.run_event_story = Mock()

        runner.run()

        runner.run_event_story.assert_called_once_with()
        self.assertTrue(config.Scheduler_Enable)
        config.task_delay.assert_called_once_with(server_update=True)

    def test_skipped_minigame_event_also_updates_schedule(self):
        """无常规活动剧情的活动提前返回时，仍遵守关闭或延后规则避免无限重选。"""
        config_disable = self.make_bound_config(disable_after_run=True, enable=True, event='event_20260226_cn')
        runner_disable = EventStoryBase(config=config_disable, device=Mock())
        runner_disable.run_event_story = Mock()
        runner_disable.run()
        runner_disable.run_event_story.assert_not_called()
        self.assertEqual(config_disable.modified.get('EventStory.Scheduler.Enable'), False)

        config_delay = self.make_bound_config(disable_after_run=False, enable=True, event='event_20260226_cn')
        config_delay.task_delay = Mock()
        runner_delay = EventStoryBase(config=config_delay, device=Mock())
        runner_delay.run_event_story = Mock()
        runner_delay.run()
        runner_delay.run_event_story.assert_not_called()
        config_delay.task_delay.assert_called_once_with(server_update=True)


if __name__ == '__main__':
    unittest.main()
