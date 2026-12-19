"""活动每日 SP 挑战次数上限识别与次日排期回归测试。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from module.base.button import Button
from module.campaign.run import CampaignRun
from module.config.config import TaskEnd
from module.event.campaign_sp import (
    CampaignSP,
    SP_DAILY_LIMIT_REACHED,
    get_sp_tries_area,
    is_event_sp_task,
    match_sp_daily_limit_text,
    parse_sp_daily_remain,
)
from module.exception import RequestHumanTakeover, ScriptEnd
from module.map.map_operation import MapOperation
from tests.test_farming_combat_config import make_config


class EventSpDailyLimitTextTests(unittest.TestCase):
    def test_is_event_sp_task_only_matches_event_sp(self):
        self.assertTrue(is_event_sp_task(SimpleNamespace(task=SimpleNamespace(command='EventSp')), stage='sp'))
        self.assertTrue(is_event_sp_task(SimpleNamespace(task=SimpleNamespace(command='EventSp'))))
        self.assertFalse(is_event_sp_task(SimpleNamespace(task=SimpleNamespace(command='EventSp')), stage='d3'))
        for command in ('Event', 'Event2', 'EventA', 'Main', 'Hard', 'CoalitionSp', 'RaidDaily'):
            with self.subTest(command=command):
                self.assertFalse(is_event_sp_task(SimpleNamespace(task=SimpleNamespace(command=command)), stage='sp'))

    def test_get_sp_tries_area_tracks_entrance_position_and_clamps(self):
        entrance = Button(area=(547, 351, 577, 371), color=(), button=(547, 351, 577, 371), name='sp')
        self.assertEqual(get_sp_tries_area(entrance, (720, 1280, 3), server='cn'), (692, 301, 867, 336))
        self.assertEqual(get_sp_tries_area(entrance, (720, 1280, 3), server='en'), (682, 301, 977, 336))

        edge_entrance = Button(area=(1250, 351, 1275, 371), color=(), button=(1250, 351, 1275, 371), name='sp')
        self.assertIsNone(get_sp_tries_area(edge_entrance, (720, 1280, 3), server='cn'))
        self.assertIsNone(get_sp_tries_area(SimpleNamespace(button=()), (720, 1280, 3), server='cn'))

    def test_parse_sp_daily_remain_all_servers(self):
        cases = [
            ('cn', '今日次数:1/1', 1),
            ('cn', '今日次数:0/1', 0),
            ('cn', '今日次数：0/1', 0),
            ('cn', '今日次数:0/1了', 0),
            ('cn', '一今日次数:0/1一一', 0),
            ('tw', '今日次數：1/1', 1),
            ('tw', '今日次數：0/1', 0),
            ('jp', '残り回数： 1/1', 1),
            ('jp', '残り回数： 0/1', 0),
            ('en', 'Attempts Remaining: 1/1', 1),
            ('en', 'Attempts Remaining: 0/1', 0),
            # 严格边界：缺标签、缺斜杠、非法分数均返回 None，不误跳过未打 SP
            ('cn', '0/1', None),
            ('cn', '今日次数:01', None),
            ('cn', '今日次数:0/0', None),
            ('cn', '今日次数:2/1', None),
            ('cn', 'SP「空庭绘梦」', None),
            ('cn', '', None),
        ]
        for server, text, expected in cases:
            with self.subTest(server=server, text=text):
                self.assertEqual(parse_sp_daily_remain(text, server=server), expected)

    def test_match_sp_daily_limit_text_all_servers_and_negatives(self):
        positives = [
            ('cn', 'SP关卡每日挑战次数已达上限'),
            ('cn', 'iSP关卡每日挑战次数已达上限'),
            ('cn', '个SP关卡每日挑战次数已达上限'),
            ('tw', 'SP關卡每日挑戰次數已達上限'),
            ('tw', 'iSP關卡每日挑戰次數已達上限'),
            ('en', 'You cannot sortie any more today.'),
            ('en', 'i You cannot sortie any more today'),
            ('jp', '今日はこれ以上出撃できません'),
            ('jp', 'i今日はこれ以上出撃できません'),
        ]
        for server, text in positives:
            with self.subTest(kind='positive', server=server, text=text):
                self.assertTrue(match_sp_daily_limit_text(text, server=server))

        negatives = [
            ('cn', '困难关卡每日挑战次数已达上限'),
            ('cn', '舰队属性不满足条件'),
            ('cn', '指挥官等级不足'),
            ('cn', '石油不足'),
            ('cn', ''),
            ('tw', '困難關卡每日挑戰次數已達上限'),
            ('en', 'You may not challenge any more Hard stages today.'),
            ('en', 'Fleet does not meet requirements.'),
            ('jp', '出撃条件を満たしていません'),
        ]
        for server, text in negatives:
            with self.subTest(kind='negative', server=server, text=text):
                self.assertFalse(match_sp_daily_limit_text(text, server=server))


class EventSpDailyLimitFlowTests(unittest.TestCase):
    def _make_runner(self, task='EventSp', stage='sp', folder='event_20261216_cn'):
        config = make_config(task, Campaign={'Event': folder, 'Name': stage})
        config.task_delay = Mock()
        config.task_switched = Mock(return_value=False)
        config.update = Mock()
        device = Mock(has_cached_image=True, image=np.zeros((720, 1280, 3), dtype=np.uint8))
        runner = CampaignSP(config, device) if task == 'EventSp' else CampaignRun(config, device)
        campaign = SimpleNamespace(
            config=SimpleNamespace(
                Campaign_Mode='normal',
                MAP_IS_ONE_TIME_STAGE=False,
                LV_TRIGGERED=False,
                GET_SHIP_TRIGGERED=False,
                modified={},
                update=Mock(),
                cross_get=Mock(return_value={}),
            ),
            device=device,
            ENTRANCE=Button(area=(547, 351, 577, 371), color=(), button=(547, 351, 577, 371), name=stage),
            auto_search_oil_limit_triggered=False,
            auto_search_coin_limit_triggered=False,
            map_is_auto_search=False,
            event_time_limit_triggered=Mock(return_value=False),
            event_pt_limit_triggered=Mock(return_value=False),
            get_event_pt_limit=Mock(return_value=0),
            is_in_map=Mock(return_value=False),
            is_in_auto_search_menu=Mock(return_value=False),
            ensure_campaign_ui=Mock(return_value=True),
            ensure_auto_search_exit=Mock(),
            handle_map_stop=Mock(),
            run=Mock(),
        )
        runner.load_campaign = Mock(side_effect=lambda name, folder='campaign_main': (
            setattr(runner, 'campaign', campaign),
            setattr(runner, 'name', name),
            setattr(runner, 'folder', folder),
            setattr(runner, 'stage', stage),
            True,
        )[-1])
        runner.disable_raid_on_event = Mock()
        runner.handle_commission_notice = Mock()
        runner.ui_page_appear = Mock(return_value=False)
        runner.triggered_stop_condition = Mock(return_value=False)
        return runner, campaign

    def test_stage_screen_zero_remain_delays_event_sp_without_entering(self):
        runner, campaign = self._make_runner(task='EventSp', stage='sp')
        with patch('module.event.campaign_sp.get_sp_daily_remain', return_value=0) as checker:
            with self.assertRaises(TaskEnd):
                runner.run()

        checker.assert_called_once()
        campaign.run.assert_not_called()
        runner.config.task_delay.assert_called_once_with(server_update=True)

    def test_stage_screen_one_remain_runs_event_sp_normally(self):
        runner, campaign = self._make_runner(task='EventSp', stage='sp')
        with patch('module.event.campaign_sp.get_sp_daily_remain', return_value=1):
            runner.run()

        campaign.run.assert_called_once_with()
        self.assertEqual(runner.run_count, 1)
        runner.config.task_delay.assert_called_once_with(server_update=True)

    def test_non_event_sp_task_never_checks_sp_daily_remain(self):
        runner, campaign = self._make_runner(task='Event', stage='d3')
        with patch('module.event.campaign_sp.get_sp_daily_remain') as checker:
            runner.run('d3', folder='event_20261216_cn', total=1)

        checker.assert_not_called()
        campaign.run.assert_called_once_with()

    def test_enter_map_info_bar_fallback_delays_event_sp_to_tomorrow(self):
        runner, campaign = self._make_runner(task='EventSp', stage='sp')
        campaign.run.side_effect = ScriptEnd(SP_DAILY_LIMIT_REACHED)
        with patch('module.event.campaign_sp.get_sp_daily_remain', return_value=None):
            with self.assertRaises(TaskEnd):
                runner.run()

        campaign.run.assert_called_once_with()
        self.assertEqual(runner.run_count, 0)
        runner.config.task_delay.assert_called_once_with(server_update=True)

    def _make_map_op(self, task='EventSp', info_bars=(0, 1)):
        op = object.__new__(MapOperation)
        op.config = SimpleNamespace(
            task=SimpleNamespace(command=task),
            SERVER='cn',
            campaign_name='sp',
            DropRecord_CombatRecord=False,
            MAP_HAS_MODE_SWITCH=False,
        )
        op.device = Mock(image=np.zeros((720, 1280, 3), dtype=np.uint8))
        ctx = Mock()
        ctx.__enter__ = Mock(return_value=Mock())
        ctx.__exit__ = Mock(return_value=False)
        op.stat = Mock(new=Mock(return_value=ctx))
        op.is_in_map = Mock(return_value=False)
        op.appear = Mock(return_value=False)
        op.appear_then_click = Mock(return_value=True)
        op.handover_conflict_appear = Mock(return_value=False)
        op.handle_map_mode_switch = Mock(return_value=False)
        op.handle_auto_search_continue = Mock(return_value=False)
        op.handle_retirement = Mock(return_value=False)
        op.handle_use_data_key = Mock(return_value=False)
        op.handle_submarine_support_popup = Mock(return_value=False)
        op.handle_combat_low_emotion = Mock(return_value=False)
        op.handle_urgent_commission = Mock(return_value=False)
        op.handle_2x_book_popup = Mock(return_value=False)
        op.handle_submarine_cost_popup = Mock(return_value=False)
        op.handle_story_skip = Mock(return_value=False)
        op.handle_in_map_with_enemy_searching = Mock(return_value=False)
        op.map_is_auto_search = False
        bars = iter(info_bars)
        op.info_bar_count = Mock(side_effect=lambda: next(bars, 0))
        return op

    def test_enter_map_catches_sp_daily_limit_info_bar_immediately(self):
        op = self._make_map_op(task='EventSp', info_bars=(0, 1))
        button = Button(area=(547, 351, 577, 371), color=(), button=(547, 351, 577, 371), name='sp')
        with patch('module.event.campaign_sp.is_sp_daily_limit_info_bar', return_value=True) as info_check:
            with self.assertRaises(ScriptEnd) as ctx:
                op.enter_map(button, mode='normal', skip_first_screenshot=True)

        self.assertEqual(str(ctx.exception), SP_DAILY_LIMIT_REACHED)
        info_check.assert_called_once()

    def test_enter_map_keeps_human_takeover_for_unrelated_info_bar(self):
        op = self._make_map_op(task='EventSp', info_bars=(1, 1, 1, 1, 1, 1, 1))
        button = Button(area=(547, 351, 577, 371), color=(), button=(547, 351, 577, 371), name='sp')
        with patch('module.event.campaign_sp.is_sp_daily_limit_info_bar', return_value=False), \
                patch('module.map.map_operation.Timer.reached', return_value=True):
            with self.assertRaises(RequestHumanTakeover):
                op.enter_map(button, mode='normal', skip_first_screenshot=True)

    def test_enter_map_non_event_sp_ignores_sp_daily_limit_info_bar(self):
        op = self._make_map_op(task='Event', info_bars=(1, 1, 1, 1, 1, 1, 1))
        button = Button(area=(547, 351, 577, 371), color=(), button=(547, 351, 577, 371), name='d3')
        with patch('module.event.campaign_sp.is_sp_daily_limit_info_bar', return_value=True) as info_check, \
                patch('module.map.map_operation.Timer.reached', return_value=True):
            with self.assertRaises(RequestHumanTakeover):
                op.enter_map(button, mode='normal', skip_first_screenshot=True)

        info_check.assert_not_called()


if __name__ == '__main__':
    unittest.main()
