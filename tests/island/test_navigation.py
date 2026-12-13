from contextlib import nullcontext
from functools import partial
from unittest.mock import Mock, call

import numpy as np

from module.base import timer
from module.combat.assets import GET_ITEMS_1
from module.device.control import Control
from module.device.device import Device
from module.device.method.azurpilot_android import AzurPilotAndroid
from module.exception import RequestHumanTakeover
from module.island import navigation
from module.island.assets import ISLAND_CLICK_SAFE_AREA
from module.island.navigation import IslandNavigation
from module.island_navigation.assets import (
    AIR_DROP_RUN_AWAY,
    ISLAND_ACCESS_MAP,
    ISLAND_MAP_CONFIRM,
    ISLAND_MAP_PORT,
    ISLAND_MAP_PORT_CHECK,
    ISLAND_MAP_PORT_FRIEND_CHECK,
)
from module.ui.assets import ISLAND_GOTO_ISLAND_MAP
from module.ui.page import page_island_map, page_island_phone, page_island_visit

import pytest


class TwoReadingsTimer:
    """Simulate a confirmation timer without using wall-clock sleeps."""

    def __init__(self, limit, count=0):
        self.limit = limit
        self.readings = 0
        self.initialized = False

    def start(self):
        self.initialized = True
        return self

    def clear(self):
        self.readings = 0

    def reached(self):
        self.readings += 1
        return self.initialized and self.readings >= 2


@pytest.fixture
def island():
    # The test frames set device.image to a set of visible recognition objects.
    main = IslandNavigation(config=Mock(), device=Mock(image=set()))
    main.appear = Mock(side_effect=lambda button, **_: button in main.device.image)
    main.ui_page_appear = Mock(side_effect=lambda page, **_: page in main.device.image)
    main.ui_ensure = Mock()
    main.has_white_band = Mock(return_value=False)
    main.device.stuck_timeout_override = Mock(side_effect=lambda **_: nullcontext())

    def appear_then_click(button, **kwargs):
        if main.appear(button, **kwargs):
            main.device.click(button)
            return True
        return False

    main.appear_then_click = Mock(side_effect=appear_then_click)
    return main


def use_frames(island, *sequences):
    source = iter(sequences)

    def loop(**_):
        for visible in next(source):
            island.device.image = visible
            yield visible

    island.loop = Mock(side_effect=loop)


def test_home_map_waits_for_location_and_two_loaded_frames(island, monkeypatch):
    monkeypatch.setattr(navigation, 'Timer', TwoReadingsTimer)
    use_frames(island,
               [{page_island_map, ISLAND_MAP_PORT}, {page_island_map, ISLAND_MAP_CONFIRM},
                {page_island_map, ISLAND_MAP_PORT_CHECK, ISLAND_MAP_CONFIRM}],
               [{ISLAND_GOTO_ISLAND_MAP}, set(), {ISLAND_GOTO_ISLAND_MAP}, {ISLAND_GOTO_ISLAND_MAP}])

    assert island.island_map_goto('port')
    island.ui_ensure.assert_called_once_with(page_island_map)
    assert island.device.click.call_args_list == [call(ISLAND_MAP_PORT), call(ISLAND_MAP_CONFIRM)]


@pytest.mark.parametrize('reward_visible', [False, True])
def test_map_loading_ignores_white_band_but_handles_confirmed_reward(island, monkeypatch, reward_visible):
    monkeypatch.setattr(navigation, 'Timer', TwoReadingsTimer)
    island.has_white_band.return_value = True
    loading = [set()] * 80
    if reward_visible:
        loading.append({GET_ITEMS_1})
    use_frames(island,
               [{page_island_map, ISLAND_MAP_PORT}, {page_island_map, ISLAND_MAP_PORT_CHECK, ISLAND_MAP_CONFIRM}],
               loading + [{ISLAND_GOTO_ISLAND_MAP}, {ISLAND_GOTO_ISLAND_MAP}])

    assert island.island_map_goto('port')
    island.has_white_band.assert_not_called()
    clicks = [call(ISLAND_MAP_PORT), call(ISLAND_MAP_CONFIRM)]
    if reward_visible:
        clicks.append(call(ISLAND_CLICK_SAFE_AREA))
    assert island.device.click.call_args_list == clicks


@pytest.mark.parametrize('arrives', [True, False])
def test_map_wait_allows_sixty_seconds_of_static_loading(island, monkeypatch, arrives):
    now = 100.0
    confirmed_at = None
    loading = np.full((16, 16, 3), 255, dtype=np.uint8)
    landed = np.zeros_like(loading)
    monkeypatch.setattr(timer, 'time', lambda: now)
    device = island.device
    device.stuck_timer = timer.Timer(60, count=60).start()
    device.stuck_timer_long = timer.Timer(195, count=195).start()
    device._stuck_image_timer = timer.Timer(30)
    device._prev_fingerprint = None
    device.detect_record = set()
    device.stuck_timeout_override = partial(Device.stuck_timeout_override, device)
    device.stuck_record_clear = partial(Device.stuck_record_clear, device)

    def click(button):
        nonlocal confirmed_at
        if button is ISLAND_MAP_CONFIRM:
            confirmed_at = now
        device.stuck_record_clear()

    def screenshot():
        nonlocal now
        now += 0.25
        Device.stuck_record_check(device)
        if confirmed_at is None:
            visible = {page_island_map, ISLAND_MAP_PORT, ISLAND_MAP_PORT_CHECK, ISLAND_MAP_CONFIRM}
        elif arrives and now >= confirmed_at + 60:
            visible = {ISLAND_GOTO_ISLAND_MAP}
        else:
            visible = set()
        device.image = landed if ISLAND_GOTO_ISLAND_MAP in visible else loading
        Device._check_image_stuck(device)
        device.image = visible

    device.click.side_effect = click
    device.screenshot.side_effect = screenshot
    island.has_white_band.return_value = True

    assert island.island_map_goto('port') is arrives
    assert device.click.call_args_list == [call(ISLAND_MAP_PORT), call(ISLAND_MAP_CONFIRM)]
    assert device._stuck_image_timer.limit == 30
    assert device.stuck_timer.limit == 60
    if arrives:
        assert 61 < now - confirmed_at < 65
        assert Device.stuck_record_check(device) is False
    else:
        assert 65 < now - confirmed_at < 66


def test_white_band_reward_clicks_are_throttled(island, monkeypatch):
    now = 100.0
    monkeypatch.setattr(timer, 'time', lambda: now)
    island.has_white_band.return_value = True

    assert island.handle_island_get_items()
    for step in range(1, 10):
        now = 100.0 + step * 0.2
        assert not island.handle_island_get_items()
    now = 102.01
    assert island.handle_island_get_items()

    assert island.device.click.call_args_list == [call(ISLAND_CLICK_SAFE_AREA)] * 2


def test_friend_map_uses_friend_location_and_scene_confirmation(island, monkeypatch):
    monkeypatch.setattr(navigation, 'Timer', TwoReadingsTimer)
    friend_scene = {ISLAND_ACCESS_MAP, AIR_DROP_RUN_AWAY}
    island.device.image = friend_scene
    use_frames(island,
               [friend_scene, {page_island_map}],
               [{page_island_map, ISLAND_MAP_PORT},
                {page_island_map, ISLAND_MAP_PORT_CHECK, ISLAND_MAP_CONFIRM},
                {page_island_map, ISLAND_MAP_PORT_FRIEND_CHECK, ISLAND_MAP_CONFIRM}],
               [{ISLAND_GOTO_ISLAND_MAP}, friend_scene, friend_scene])

    assert island.island_map_goto('port')
    island.ui_ensure.assert_not_called()
    assert island._visiting_friend
    assert island.device.click.call_args_list == [
        call(ISLAND_ACCESS_MAP), call(ISLAND_MAP_PORT), call(ISLAND_MAP_CONFIRM),
    ]


def test_visit_needs_consecutive_friend_frames(island, monkeypatch):
    monkeypatch.setattr(navigation, 'Timer', TwoReadingsTimer)
    friend_scene = {ISLAND_ACCESS_MAP, AIR_DROP_RUN_AWAY}
    use_frames(island, [friend_scene, set(), friend_scene])
    visit = Mock()

    assert not island.check_visit_friend_island(visit)
    assert not island._visiting_friend
    island.device.click.assert_called_once_with(visit)


def test_exit_checks_return_to_visit_list(island):
    island._visiting_friend = True
    use_frames(island, [{ISLAND_ACCESS_MAP, AIR_DROP_RUN_AWAY}, {page_island_visit}])

    assert island.exit_friend_island()
    assert not island._visiting_friend
    island.device.click.assert_called_once_with(AIR_DROP_RUN_AWAY)


def test_visit_page_is_linked_to_the_island_phone():
    assert page_island_visit in page_island_phone.links
    assert page_island_phone in page_island_visit.links


def test_switch_failure_stops_remaining_delivery_walk(island):
    island.config.cross_get.return_value = 'right 700, switch, up 900'
    island.island_walk_switch_restaurant = Mock(return_value=False)

    assert not island.island_walk_route('DailyBulaimei')
    island.device.island_swipe_hold.assert_called_once_with((218, 507), (282, 507), 700)


@pytest.mark.parametrize('rule', ['', 'down 1.2s, left 150ms', 'down-left 1050'])
def test_own_supply_uses_standard_down_then_left_steps(island, rule):
    island.config.cross_get.return_value = rule

    assert island.island_walk_route('OwnAirDrop') is True

    assert island.device.island_swipe_hold.call_args_list == [
        call((218, 507), (218, 572), 1200),
        call((218, 507), (152, 507), 150),
    ]


def test_misdirected_pickup_retry_uses_default_steps(island):
    island.config.cross_get.return_value = 'right 800, up 750, down 700'

    assert island.island_walk_composite_durations('AirDropRetry', 3) == [500, 500, 500]


@pytest.mark.parametrize('method', ['minitouch', 'MaaTouch', 'uiautomator2', 'azurpilot_android'])
def test_island_walk_backend_respects_duration_units(method):
    device = Mock()
    device.config.Emulator_ControlMethod = method

    Control.island_swipe_hold(device, (10, 10), (10, 30), 2000)

    if method == 'azurpilot_android':
        device.swipe_azurpilot_android.assert_called_once_with(
            [10, 10], [10, 30], 2.25,
        )
    else:
        backend = getattr(device, 'island_swipe_hold_' + method.lower())
        backend.assert_called_once_with([10, 10], [10, 30], 2000)


def test_own_supply_uses_standard_bridge_conversion_for_both_steps(island):
    island.config.cross_get.return_value = 'down 1200, left 150'
    device = island.device
    device.config.Emulator_ControlMethod = 'azurpilot_android'
    device.swipe_azurpilot_android = partial(AzurPilotAndroid.swipe_azurpilot_android, device)
    device.island_swipe_hold = partial(Control.island_swipe_hold, device)

    assert island.island_walk_route('OwnAirDrop') is True

    assert device._azurpilot_android_call_ok.call_args_list == [
        call({'method': 'swipe', 'x1': 218, 'y1': 507, 'x2': 218, 'y2': 572, 'duration': 1349}),
        call({'method': 'swipe', 'x1': 218, 'y1': 507, 'x2': 152, 'y2': 507, 'duration': 168}),
    ]
    device.drag.assert_not_called()


def test_unsupported_walk_backend_does_not_inject_input():
    device = Mock()
    device.config.Emulator_ControlMethod = 'ADB'
    with pytest.raises(RequestHumanTakeover, match='ADB'):
        Control.island_swipe_hold(device, (10, 10), (10, 30), 2000)
    assert not device.mock_calls
