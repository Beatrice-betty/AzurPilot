from unittest.mock import Mock, call

import pytest

from module.api.protocol import ApiError
from module.api.runtime_service import RuntimeService
from module.island import walk_playback
from module.island.walk import ISLAND_WALK_ROUTES, IslandWalkRequest
from module.runtime.process_manager import ProcessManager
from module.runtime.worker_events import WorkerResult
from module.ui.page import page_island, page_island_visit


@pytest.fixture
def playback():
    task = object.__new__(walk_playback.IslandWalkPlayback)
    task.device = Mock()
    task.ui_page_appear = Mock(return_value=False)
    task.is_in_friend_island = Mock(return_value=False)
    task.ui_ensure = Mock()
    task.island_map_goto = Mock(return_value=True)
    task.island_walk_route = Mock(return_value=True)
    task._find_friend_freebie = Mock(return_value=True)
    task.island_move = Mock()
    return task


def test_all_configured_walks_have_a_playback_start():
    assert set(ISLAND_WALK_ROUTES) == walk_playback.ROUTE_DESTINATIONS.keys() | walk_playback.FRIEND_ROUTES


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


def test_route_api_validates_the_route_before_launching_the_worker():
    runtime = object.__new__(RuntimeService)
    runtime.start = Mock()
    with pytest.raises(ApiError, match='未知的岛屿走位规则'):
        runtime.play_island_walk('ap', 'Unknown')
    runtime.start.assert_not_called()

    runtime.play_island_walk('ap', 'DailyAobulaien')

    runtime.start.assert_called_once_with('ap', IslandWalkRequest('DailyAobulaien'))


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
