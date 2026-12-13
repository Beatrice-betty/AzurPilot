from datetime import datetime, timedelta
from unittest.mock import Mock, call

import numpy as np
import pytest

from module.exception import GameStuckError
from module.island import freebie


@pytest.fixture
def task():
    instance = freebie.IslandFreebie.__new__(freebie.IslandFreebie)
    instance.config = Mock(SERVER='cn', IslandFreebie_Share=True, IslandFreebie_VisitOtherIsland=True)
    instance.device = Mock()
    return instance


@pytest.mark.parametrize('visit_enabled', [False, True])
@pytest.mark.parametrize('server', ['cn', 'en', 'jp', 'tw'])
def test_run_claims_and_shares_own_supplies_before_optional_visits(task, visit_enabled, server):
    task.config.IslandFreebie_VisitOtherIsland = visit_enabled
    task.config.SERVER = server
    visits_supported = visit_enabled and server in ('cn', 'en')
    actions = Mock()
    actions.move.return_value = True
    task.ui_ensure = actions.ensure
    task.island_freebie_notice_appear = actions.notice
    task.freebie_move_to = actions.move
    task.freebie_claim = actions.claim
    task.freebie_receive = actions.receive
    task.freebie_share = actions.share
    task._schedule_friend_freebies = actions.visit

    task.run()

    assert actions.mock_calls == [
        call.ensure(freebie.page_island_manage), call.move(), call.claim(), call.receive(), call.share()
    ] + ([call.visit()] if visits_supported else [])
    if visits_supported:
        task.config.task_delay.assert_not_called()
    else:
        task.config.task_delay.assert_called_once_with(server_update=True)


def test_own_supply_shortcut_taps_the_management_button_without_checking_its_notice(task, monkeypatch):
    pages = iter((freebie.page_island_manage, freebie.page_island_phone, freebie.page_island))
    current_page = None

    def frames(**kwargs):
        nonlocal current_page
        for current_page in pages:
            yield None

    task.loop = Mock(side_effect=frames)
    task.ui_page_appear = Mock(side_effect=lambda page: page is current_page)
    task.island_freebie_notice_appear = Mock(return_value=False)
    monkeypatch.setattr(freebie, 'Timer', Mock())
    freebie.Timer.return_value.reached_and_reset.return_value = True

    assert task.freebie_move_to() is True
    task.island_freebie_notice_appear.assert_not_called()
    task.loop.assert_called_once_with(timeout=30, skip_first=False)
    assert task.device.click.call_args_list == [
        call(freebie.ISLAND_FREEBIE_AVAILABLE), call(freebie.ISLAND_PHONE_GOTO_ISLAND),
    ]


@pytest.mark.parametrize(
    ('route', 'down_ms', 'left_ms'),
    [
        ('', 1200, 150),
        ('invalid', 1200, 150),
        ('down 800, left 100', 800, 100),
        ('down 800ms, left 0.1s', 800, 100),
        ('down-left 800', 914, 114),
        ('down-left 1050', 1200, 150),
    ],
)
def test_own_supply_moves_then_checks_the_fresh_frame_before_clicking(task, route, down_ms, left_ms):
    task.config.cross_get.return_value = route
    task.appear = Mock(return_value=False)
    task.appear_then_click = Mock()

    assert task.freebie_receive() is False

    task.config.cross_get.assert_called_once_with('IslandGeneral.IslandWalk.OwnAirDrop', default='')
    assert task.device.mock_calls == [
        call.island_swipe_hold((218, 507), (218, 572), down_ms),
        call.island_swipe_hold((218, 507), (152, 507), left_ms),
        call.screenshot(),
    ]
    task.appear.assert_called_once_with(freebie.ISLAND_FREEBIE_RECEIVE, offset=(20, 20))
    task.appear_then_click.assert_not_called()


def test_own_supply_clicks_receive_after_the_prompt_is_visible(task, monkeypatch):
    actions = Mock()
    task.island_walk_route = actions.walk
    task.device.screenshot = actions.screenshot
    task.appear = actions.appear
    task.appear_then_click = actions.click
    task.handle_island_additional = Mock(return_value=False)
    task.loop = Mock(return_value=iter([0, 1]))
    actions.walk.return_value = True
    actions.appear.return_value = True
    actions.click.side_effect = [True, False]
    monkeypatch.setattr(freebie, 'Timer', Mock())
    freebie.Timer.return_value.reset.return_value.reached.return_value = True

    assert task.freebie_receive() is True

    assert actions.mock_calls == [
        call.walk('OwnAirDrop'), call.screenshot(), call.appear(freebie.ISLAND_FREEBIE_RECEIVE, offset=(20, 20)),
        call.click(freebie.ISLAND_FREEBIE_RECEIVE, offset=(20, 20), interval=3),
        call.click(freebie.ISLAND_FREEBIE_RECEIVE, offset=(20, 20), interval=3),
        call.appear(freebie.ISLAND_FREEBIE_SHARE, offset=(20, 20)),
    ]
    task.loop.assert_called_once_with(timeout=30, skip_first=True)


@pytest.mark.parametrize(
    ('hour', 'exhausted', 'expected_hour', 'expected_day'),
    [(12, False, 17, 4), (21, False, 23, 4), (23, False, 1, 5), (12, True, 1, 5)],
)
def test_friend_retry_uses_cooldown_and_server_day(task, monkeypatch, hour, exhausted, expected_hour, expected_day):
    now = datetime(2026, 12, 4, hour)
    reset = datetime(2026, 12, 5)
    monkeypatch.setattr(freebie, 'current_time', lambda: now)
    monkeypatch.setattr(freebie, 'get_server_next_update', Mock(return_value=reset))
    task.config.IslandFreebie_NextVisitTime = now - timedelta(minutes=1)
    task._visit_available_freebies = Mock(return_value=exhausted)

    task._schedule_friend_freebies()

    expected = datetime(2026, 12, expected_day, expected_hour)
    assert task.config.IslandFreebie_NextVisitTime == expected
    task._visit_available_freebies.assert_called_once_with()
    task.config.task_delay.assert_called_once_with(server_update=True, target=expected)


def test_future_friend_visit_is_retained_on_own_refill_run(task, monkeypatch):
    now = datetime(2026, 12, 4, 12)
    monkeypatch.setattr(freebie, 'current_time', lambda: now)
    expected = now + timedelta(hours=2)
    task.config.IslandFreebie_NextVisitTime = expected
    task._visit_available_freebies = Mock()

    task._schedule_friend_freebies()

    task._visit_available_freebies.assert_not_called()
    assert task.config.IslandFreebie_NextVisitTime == expected
    task.config.task_delay.assert_called_once_with(server_update=True, target=expected)


@pytest.mark.parametrize(
    ('attempts', 'exhausted', 'visits'),
    [([0], True, 0), ([None], False, 0), ([2, 1, 0], True, 2), ([2, 2], False, 1), ([2, None], False, 1)],
)
def test_friend_claim_rechecks_quota_after_returning(task, attempts, exhausted, visits):
    actions = Mock()
    actions.quota.side_effect = attempts
    task._read_friend_freebie_attempts = actions.quota
    task._find_friend_freebie = actions.find
    task._collect_friend_freebie = actions.collect
    task.exit_friend_island = actions.leave

    assert task._visit_available_freebies() is exhausted
    assert actions.mock_calls == [call.quota()] + [call.find(), call.collect(), call.leave(), call.quota()] * visits


def test_failed_friend_exit_requests_game_recovery(task):
    task._read_friend_freebie_attempts = Mock(return_value=2)
    task._find_friend_freebie = Mock(return_value=True)
    task._collect_friend_freebie = Mock()
    task.exit_friend_island = Mock(return_value=False)

    with pytest.raises(GameStuckError, match='Could not leave a friend island'):
        task._visit_available_freebies()

    task._read_friend_freebie_attempts.assert_called_once_with()


def test_fully_read_zero_quota_is_distinct_from_a_missing_counter(task, monkeypatch):
    monkeypatch.setattr(freebie, 'DigitCounter', Mock())
    ocr = freebie.DigitCounter.return_value.ocr
    ocr.side_effect = [(0, 0, 0), (1, 1, 2), (0, 2, 2), (0, 2, 2)]
    task.ui_ensure = Mock()
    task.ui_page_appear = Mock(return_value=True)
    task.loop = Mock(return_value=iter(range(4)))

    assert task._read_friend_freebie_attempts() == 0
    assert ocr.call_count == 4


def test_friend_route_checks_reward_before_each_fallback_move(task):
    task.island_walk_route = Mock()
    task.island_walk_composite_durations = Mock(return_value=[300, 400, 500])
    task.is_in_friend_island = Mock(return_value=True)
    task.island_move = Mock()
    task._receive_friend_freebie = Mock(side_effect=[False, False, True])

    task._collect_friend_freebie()

    task.island_walk_route.assert_called_once_with('AirDrop')
    task.island_walk_composite_durations.assert_called_once_with('AirDropRetry', 3)
    assert task.island_move.call_args_list == [call('up', 300), call('right', 400)]


def test_friend_reward_confirmation_closes_popup_without_second_click(task, monkeypatch):
    task.loop = Mock(return_value=iter(range(3)))
    task.handle_island_get_items = Mock(side_effect=[True, False])
    task.is_in_friend_island = Mock(return_value=True)
    task.appear = Mock(return_value=False)
    task.image_crop = Mock(return_value=np.full((30, 225, 3), 250, dtype=np.uint8))
    monkeypatch.setattr(freebie, 'Timer', Mock())
    freebie.Timer.return_value.reached.return_value = True

    assert task._receive_friend_freebie() is True
    task.device.click.assert_called_once_with(freebie.FRIEND_FREEBIE_BUBBLE)
    task.image_crop.assert_called_once()


def test_share_bubble_is_ignored_during_friend_claim(task):
    task.loop = Mock(return_value=iter([0]))
    task.is_in_friend_island = Mock(return_value=True)
    task.appear = Mock(side_effect=lambda button, **_: button is freebie.ISLAND_FREEBIE_SHARE)

    assert task._receive_friend_freebie() is False
    task.device.click.assert_not_called()


def test_friend_gift_icon_matches_the_correct_visible_visit_row(task):
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    gift = freebie.TEMPLATE_AIR_DROP.image
    height, width = gift.shape[:2]
    for x, y in [(666, 308), (663, 107), (665, 653)]:
        image[y:y + height, x:x + width] = gift
    task.device.image = image

    buttons = list(task._friend_freebie_buttons())

    assert [button.area for button in buttons] == [(888, 132, 961, 156), (891, 333, 964, 357)]


def test_inaccessible_friend_does_not_prevent_searching_the_next_row(task):
    first, second = object(), object()
    task.ui_page_appear = Mock(return_value=True)
    task._friend_freebie_buttons = Mock(return_value=iter([first, second]))
    task.check_visit_friend_island = Mock(side_effect=[False, True])

    assert task._find_friend_freebie() is True
    assert task.check_visit_friend_island.call_args_list == [call(first), call(second)]
    task.device.swipe_vector.assert_not_called()
