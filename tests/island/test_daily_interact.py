from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from module.island import daily_interact as interact


@pytest.fixture
def task():
    module = object.__new__(interact.IslandDailyInteract)
    module.config = SimpleNamespace(SERVER='cn', IslandDailyInteract_WeeklyPhoto=True,
                                    task_delay=Mock())
    module.device = SimpleNamespace(click=Mock())
    module.handle_island_get_items = Mock(return_value=False)
    return module


def test_failed_cat_still_attempts_daily_errands_and_weekly_photo(task):
    task.ui_ensure = Mock()
    task.pet_cat = Mock(return_value=False)
    task.daily_delivery = Mock(return_value=True)
    task.weekly_photo = Mock(return_value=True)

    task.run()

    task.daily_delivery.assert_has_calls([
        call('JUU速运', interact.TEMPLATE_JUU_EXPRESS_TASK_ICON, interact.JUU_EXPRESS_STOPS),
        call('商区外送服务', interact.TEMPLATE_BUSINESS_DELIVERY_TASK_ICON, interact.BUSINESS_DELIVERY_STOPS),
    ])
    task.weekly_photo.assert_called_once_with()
    task.config.task_delay.assert_called_once_with(minute=60)


@pytest.mark.parametrize('photo_enabled', [True, False])
def test_en_runs_localized_actions_and_schedules_next_day(task, monkeypatch, photo_enabled):
    next_run = datetime(2026, 12, 5, 3)
    schedule = Mock(return_value=next_run)
    monkeypatch.setattr(interact, 'get_server_next_update', schedule)
    task.config.SERVER = 'en'
    task.config.IslandDailyInteract_WeeklyPhoto = photo_enabled
    task.ui_ensure = Mock()
    task.pet_cat = Mock(return_value=True)
    task.daily_delivery = Mock()
    task.weekly_photo = Mock(return_value=True)

    task.run()

    task.pet_cat.assert_called_once_with()
    task.daily_delivery.assert_not_called()
    assert task.weekly_photo.call_count == int(photo_enabled)
    schedule.assert_called_once_with('03:00')
    task.config.task_delay.assert_called_once_with(target=next_run)


def test_plan_error_is_distinguished_from_missing_errand(task):
    task._open_plan_tab = Mock(side_effect=[False, True])
    task._find_plan_task = Mock(return_value=None)
    task._leave_plan = Mock(return_value=True)
    task._deliver_at_stop = Mock()

    assert not task.daily_delivery('JUU速运', interact.TEMPLATE_JUU_EXPRESS_TASK_ICON, interact.JUU_EXPRESS_STOPS)
    task._find_plan_task.assert_not_called()
    assert task.daily_delivery('JUU速运', interact.TEMPLATE_JUU_EXPRESS_TASK_ICON, interact.JUU_EXPRESS_STOPS)
    task._leave_plan.assert_called_once_with()
    task._deliver_at_stop.assert_not_called()


def test_business_delivery_uses_bulaimei_cafe_route_and_requires_confirmation(task):
    bulaimei = next(stop for stop in interact.BUSINESS_DELIVERY_STOPS if stop[2] == 'DailyBulaimei')
    nav = Mock()
    nav.map.return_value = True
    nav.walk.side_effect = [False, True]
    task.island_map_goto = nav.map
    task.island_walk_route = nav.walk
    task.loop = Mock(return_value=[None])
    task.appear_then_click = Mock(return_value=True)
    task._confirm_interaction = Mock(return_value=True)

    assert task._deliver_at_stop(*bulaimei)

    assert nav.mock_calls == [call.map('port'), call.walk('DailyBulaimei'),
                              call.map('port'), call.walk('DailyBulaimei')]
    task.appear_then_click.assert_called_once_with(
        interact.BUSINESS_DELIVERY_BULAIMEI_INTERACT, offset=(20, 20), interval=2)
    task._confirm_interaction.assert_called_once_with(interact.ROUTE_THREE_OPTION_COMPLETE)


def test_delivery_can_resume_at_completed_stop(task):
    task.island_map_goto = Mock(return_value=True)
    task.island_walk_route = Mock(return_value=True)
    task.loop = Mock(return_value=[None])
    task.appear_then_click = Mock(return_value=False)
    task.appear = Mock(return_value=True)
    task._confirm_interaction = Mock()
    stop = interact.JUU_EXPRESS_STOPS[0]

    assert task._deliver_at_stop(*stop)

    task.appear.assert_called_once_with(stop[-1], offset=(20, 20))
    task._confirm_interaction.assert_not_called()


def test_repeated_weekly_plan_entry_is_bounded(task):
    task._open_plan_tab = Mock(return_value=True)
    task._find_plan_task = Mock(return_value=object())
    task._start_photo_task = Mock(return_value=True)
    task._take_weekly_photos = Mock(return_value=True)
    task._leave_plan = Mock(return_value=True)
    task._leave_photo_mode = Mock(return_value=True)

    assert not task.weekly_photo()

    assert task._start_photo_task.call_count == interact.MAX_WEEKLY_PHOTO_TASKS
    assert task._open_plan_tab.call_count == interact.MAX_WEEKLY_PHOTO_TASKS + 1
    task._leave_plan.assert_called_once_with()


def use_photo_frames(task, monkeypatch, frames):
    monkeypatch.setattr(interact, 'Timer', lambda _: SimpleNamespace(reached_and_reset=lambda: True))
    task.ui_page_appear = lambda _: task.device.image == 'phone'
    task.appear = lambda button, **_: button is interact.WEEKLY_PHOTO_CAMERA and task.device.image == 'camera'

    def loop(**kwargs):
        assert kwargs == {'timeout': 40, 'skip_first': False}
        for frame in frames:
            task.device.image = frame
            yield frame

    task.loop = loop


def test_weekly_confirms_three_photos_after_previews_close(task, monkeypatch):
    use_photo_frames(task, monkeypatch, ['camera', 'preview'] * 3 + ['camera'])

    assert task._take_weekly_photos()

    assert task.device.click.call_args_list == [
        call(interact.WEEKLY_PHOTO_CAMERA), call(interact.WEEKLY_PHOTO_IDLE),
    ] * 3


def test_weekly_camera_that_never_opens_preview_cannot_finish(task, monkeypatch):
    use_photo_frames(task, monkeypatch, ['camera'] * 6)

    assert not task._take_weekly_photos()

    assert task.device.click.call_args_list == [call(interact.WEEKLY_PHOTO_CAMERA)] * 6


def test_weekly_return_to_phone_is_not_a_preview(task, monkeypatch):
    use_photo_frames(task, monkeypatch, ['camera', 'phone'])

    assert not task._take_weekly_photos()

    task.device.click.assert_called_once_with(interact.WEEKLY_PHOTO_CAMERA)


@pytest.mark.parametrize('reward_received', [False, True])
def test_delivery_can_confirm_a_reward_even_if_the_completed_row_closes(task, monkeypatch, reward_received):
    monkeypatch.setattr(interact, 'STORY_SKIP_3', Mock(match_luma=Mock(return_value=False)))
    task.device.image = None
    task.device.stuck_record_add = Mock()
    task.loop = Mock(return_value=[None, None])
    task.handle_island_get_items.side_effect = [reward_received, False]
    task.appear = Mock(return_value=False)
    task.ui_page_appear = Mock(return_value=True)

    assert task._confirm_interaction(interact.ROUTE_TWO_OPTION_COMPLETE) is reward_received
