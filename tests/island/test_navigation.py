from unittest.mock import Mock, call

from module.device.control import Control
from module.exception import RequestHumanTakeover
from module.island import navigation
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
from module.ui.page import page_island_manage, page_island_map, page_island_visit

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
    main.handle_island_additional = Mock(return_value=False)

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


def test_visit_page_is_linked_to_upstream_management():
    assert page_island_visit in page_island_manage.links
    assert page_island_manage in page_island_visit.links


def test_switch_failure_stops_remaining_delivery_walk(island):
    island.config.cross_get.return_value = 'right 700, switch, up 900'
    island.island_walk_switch_restaurant = Mock(return_value=False)

    assert not island.island_walk_route('DailyBulaimei')
    island.device.island_swipe_hold.assert_called_once_with((218, 507), (282, 507), 700)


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


def test_unsupported_walk_backend_does_not_inject_input():
    device = Mock()
    device.config.Emulator_ControlMethod = 'ADB'
    with pytest.raises(RequestHumanTakeover, match='ADB'):
        Control.island_swipe_hold(device, (10, 10), (10, 30), 2000)
    assert not device.mock_calls
