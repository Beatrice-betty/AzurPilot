from unittest.mock import Mock, call

import pytest

from module.api.protocol import ApiError
from module.api.runtime_service import RuntimeService
from module.base import timer
from module.island import walk_playback
from module.island.assets import ISLAND_FREEBIE_AVAILABLE
from module.island.walk import ISLAND_WALK_ROUTES, IslandWalkRequest
from module.runtime.process_manager import ProcessManager
from module.runtime.worker_events import WorkerResult
from module.ui.assets import ISLAND_PHONE_GOTO_ISLAND
from module.ui.page import page_island, page_island_manage, page_island_phone, page_island_visit


@pytest.fixture
def playback():
    task = object.__new__(walk_playback.IslandWalkPlayback)
    task.device = Mock()
    task.ui_page_appear = Mock(return_value=False)
    task.is_in_friend_island = Mock(return_value=False)
    task.ui_ensure = Mock()
    task.island_map_goto = Mock(return_value=True)
    task.island_walk_route = Mock(return_value=True)
    task.island_freebie_notice_appear = Mock(return_value=False)
    task.freebie_move_to = Mock(return_value=True)
    task.freebie_claim = Mock()
    task.freebie_receive = Mock()
    task.freebie_share = Mock()
    task._find_friend_freebie = Mock(return_value=True)
    task.island_move = Mock()
    return task


def test_all_configured_walks_have_a_playback_start():
    assert set(ISLAND_WALK_ROUTES) == (
        walk_playback.ROUTE_DESTINATIONS.keys() | walk_playback.FRIEND_ROUTES | {'OwnAirDrop'}
    )


@pytest.mark.parametrize(('route', 'destination'), [
    ('DailyAobulaien', 'mine_forest'), ('DailyHemo', 'farm'), ('DailyAmoma', 'port_business'),
    ('DailyBulaimei', 'port'), ('DailyLuxi', 'nursery'), ('PearlAssembly', 'assembly'),
])
def test_playback_travels_to_the_route_start_before_walking(playback, route, destination):
    order = Mock()
    order.attach_mock(playback.ui_ensure, 'ensure')
    order.attach_mock(playback.island_map_goto, 'travel')
    order.attach_mock(playback.island_walk_route, 'walk')

    assert playback.run(route) is True

    assert order.mock_calls == [
        call.ensure(page_island, recover_unknown=False), call.travel(destination), call.walk(route),
    ]


def test_failed_map_navigation_does_not_start_the_walk(playback):
    playback.island_map_goto.return_value = False

    assert playback.run('DailyAobulaien') is False

    playback.island_walk_route.assert_not_called()


def test_own_supply_playback_leaves_friend_island_and_walks_without_claiming(playback):
    playback.is_in_friend_island.return_value = True
    playback.exit_friend_island = Mock(return_value=True)
    order = Mock()
    order.attach_mock(playback.exit_friend_island, 'leave')
    order.attach_mock(playback.ui_ensure, 'ensure')
    order.attach_mock(playback.freebie_move_to, 'move_to')
    order.attach_mock(playback.island_walk_route, 'walk')

    assert playback.run('OwnAirDrop') is True

    assert order.mock_calls == [
        call.leave(), call.ensure(page_island_manage, recover_unknown=False), call.move_to(), call.walk('OwnAirDrop'),
    ]
    playback.island_freebie_notice_appear.assert_not_called()
    playback.freebie_claim.assert_not_called()
    playback.freebie_receive.assert_not_called()
    playback.freebie_share.assert_not_called()
    playback._find_friend_freebie.assert_not_called()


def test_unconfirmed_own_supply_destination_does_not_start_the_walk(playback):
    playback.freebie_move_to.return_value = False

    assert playback.run('OwnAirDrop') is False

    playback.ui_ensure.assert_called_once_with(page_island_manage, recover_unknown=False)
    playback.freebie_move_to.assert_called_once_with()
    playback.island_walk_route.assert_not_called()


@pytest.mark.parametrize(('frames', 'expected_clicks', 'moved'), [
    (
        [(50, page_island_manage), (51, None), (55, page_island_phone), (56, page_island)],
        [ISLAND_FREEBIE_AVAILABLE, ISLAND_PHONE_GOTO_ISLAND],
        True,
    ),
    (
        [(50, page_island_manage), (51, page_island_manage), (54, page_island_manage), (55, page_island)],
        [ISLAND_FREEBIE_AVAILABLE, ISLAND_FREEBIE_AVAILABLE],
        True,
    ),
    (
        [(50, page_island_phone), (51, page_island)],
        [],
        False,
    ),
    (
        [(50, page_island_manage), (51, page_island_phone), (52, None)],
        [ISLAND_FREEBIE_AVAILABLE, ISLAND_PHONE_GOTO_ISLAND],
        False,
    ),
])
def test_own_supply_shortcut_is_clicked_on_manager_page_and_requires_arrival(
    monkeypatch, frames, expected_clicks, moved,
):
    task = object.__new__(walk_playback.IslandWalkPlayback)
    task.device = Mock()
    task.ui_page_appear = Mock(side_effect=lambda expected: displayed_page is expected)
    task.island_freebie_notice_appear = Mock(return_value=False)
    displayed_page = None
    timestamp = 0

    def snapshots(**_):
        nonlocal displayed_page, timestamp
        for timestamp, displayed_page in frames:
            yield displayed_page

    task.loop = Mock(side_effect=snapshots)
    monkeypatch.setattr(timer, 'time', lambda: timestamp)

    assert task.freebie_move_to() is moved

    task.loop.assert_called_once_with(timeout=30, skip_first=False)
    assert task.device.click.call_args_list == [call(button) for button in expected_clicks]
    task.island_freebie_notice_appear.assert_not_called()


def test_friend_retry_reenters_from_spawn_and_walks_the_prefix(playback):
    playback.is_in_friend_island.return_value = True
    playback.exit_friend_island = Mock(return_value=True)
    playback.island_walk_composite_durations = Mock(return_value=[650, 750, 550])
    order = Mock()
    order.attach_mock(playback.exit_friend_island, 'leave')
    order.attach_mock(playback.ui_ensure, 'ensure')
    order.attach_mock(playback._find_friend_freebie, 'visit')
    order.attach_mock(playback.island_walk_route, 'walk')
    order.attach_mock(playback.island_move, 'move')

    assert playback.run('AirDropRetry') is True

    assert order.mock_calls == [
        call.leave(), call.ensure(page_island_visit, recover_unknown=False), call.visit(), call.walk('AirDrop'),
        call.move('up', 650), call.move('right', 750), call.move('down', 550),
    ]


def test_missing_friend_does_not_start_the_walk(playback):
    playback._find_friend_freebie.return_value = False

    assert playback.run('AirDrop') is False

    playback.island_walk_route.assert_not_called()


@pytest.mark.parametrize('route', ['DailyAobulaien', 'OwnAirDrop'])
def test_route_api_validates_the_route_before_launching_the_worker(route):
    runtime = object.__new__(RuntimeService)
    runtime.start = Mock()
    with pytest.raises(ApiError, match='未知的岛屿走位规则'):
        runtime.play_island_walk('ap', 'Unknown')
    runtime.start.assert_not_called()

    runtime.play_island_walk('ap', route)

    runtime.start.assert_called_once_with('ap', IslandWalkRequest(route))


def test_playback_does_not_interrupt_a_running_instance(tmp_path):
    runtime = object.__new__(RuntimeService)
    runtime.configs = Mock(directory=tmp_path)
    manager = Mock(alive=True)
    runtime.manager = Mock(return_value=manager)

    with pytest.raises(ApiError) as error:
        runtime.play_island_walk('ap', 'DailyAobulaien')

    assert error.value.code == 'INSTANCE_RUNNING'
    manager.start.assert_not_called()


@pytest.mark.parametrize(('walked', 'expected'), [(True, WorkerResult.FINISHED), (False, WorkerResult.ERROR)])
def test_worker_returns_the_playback_result(monkeypatch, walked, expected):
    monkeypatch.delenv('DEMO', raising=False)
    run_playback = Mock(return_value=walked)
    monkeypatch.setattr(walk_playback, 'run_island_walk', run_playback)

    result = ProcessManager._run_process('ap', IslandWalkRequest('DailyAobulaien'), Mock(), None, None, None)

    assert result is expected
    run_playback.assert_called_once_with('ap', 'DailyAobulaien')
