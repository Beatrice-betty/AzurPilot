"""「致我的主角」的关卡导航、剧情分流和地图拖动回归。"""

from pathlib import Path
from unittest.mock import Mock, call, patch

import numpy as np
import pytest

from module.base.button import Button
from module.base.utils import load_image
from module.campaign.run import CampaignRun
from module.config.config import AzurLaneConfig
from module.eventstory.eventstory import EventStory
from module.eventstory.eventstory_base import EventStoryBase
from module.exception import GameStuckError
from module.map.assets import MULTIPLE_SORTIES_RESULT_EXIT
from module.template.assets import TEMPLATE_STAGE_CLEAR_20240725, TEMPLATE_STAGE_HALF_PERCENT
from module.ui.assets import EVENT_CHECK
from module.ui.page import page_event


EVENT = 'event_20261216_cn'
STAGES = [f'{part}{index}' for part in 'abcd' for index in range(1, 4)] + ['sp']


def load_stage(stage, folder=EVENT):
    config = AzurLaneConfig('template')
    config.override(Campaign_Mode='normal', Campaign_Name=stage, Campaign_Event=folder)
    runner = CampaignRun(config=config, device=Mock())
    assert runner.load_campaign(stage, folder)
    return runner.campaign


@pytest.mark.parametrize('stage', STAGES)
def test_stage_navigation_and_boss(stage):
    campaign = load_stage(stage)
    nav = Mock()
    campaign.ui_goto_event = nav.goto
    campaign.campaign_ensure_mode_20241219 = nav.mode
    campaign.campaign_ensure_aside_20241219 = nav.aside
    campaign.campaign_ensure_chapter = nav.chapter
    campaign.campaign_set_chapter(stage)

    chapter = 'ex_sp' if stage == 'sp' else stage[0]
    aside = 'sp' if stage == 'sp' else ('part1' if chapter in ('a', 'c') else 'part2')
    assert nav.mock_calls == [call.goto(), call.mode('combat'), call.aside(aside), call.chapter(chapter)]
    assert campaign.config.Campaign_Mode == ('hard' if chapter in ('c', 'd') else 'normal')
    assert campaign.config.MAP_HAS_MODE_SWITCH == (stage != 'sp')
    assert campaign.config.MAP_IS_ONE_TIME_STAGE == (stage == 'sp')
    assert campaign.config.STAGE_ENTRANCE == ['half', '20240725']
    assert all(distance > 0 for distance in campaign.config.MAP_SWIPE_DISTANCE)
    assert campaign.config.modified == {}
    campaign.device.click.assert_not_called()

    grid = campaign.MAP
    assert grid.map_data.split().count('SP') == 2
    assert 'MB' in grid.map_data.split()
    assert len(grid.map_data.split()) == len(grid.weight_data.split()) == len(grid.flatten())
    boss, = [wave['battle'] for wave in grid.spawn_data if wave.get('boss')]
    assert f'battle_{boss}' in type(campaign).__dict__


@pytest.mark.parametrize('server', ['cn', 'en', 'jp'])
def test_story_dispatch_with_previous_coalition_selected(server):
    class StoryConfig(AzurLaneConfig):
        SERVER = server

    config = StoryConfig('template')
    config.data['Coalition'] = {'Campaign': {'Event': 'coalition_20261124'}}
    config.data['Event'] = {'Campaign': {'Event': EVENT}}
    runner = EventStory(config=config, device=Mock())
    with patch.object(EventStoryBase, 'run', autospec=True) as run:
        runner.run()
    run.assert_called_once()
    story = run.call_args.args[0]
    assert type(story) is EventStoryBase
    assert story.story_page is page_event


@pytest.mark.parametrize('method, multiplier', [
    ('adb', 'MAP_SWIPE_MULTIPLY'),
    ('minitouch', 'MAP_SWIPE_MULTIPLY_MINITOUCH'),
    ('MaaTouch', 'MAP_SWIPE_MULTIPLY_MAATOUCH'),
])
def test_swipe_uses_pixel_distance_only_on_new_maps(method, multiplier):
    old = load_stage('t1', 'event_20261022_cn')
    old.view = Mock(swipe_base=np.array([120., 90.]))
    new = load_stage('d3')
    for campaign, distance in [(old, old.view.swipe_base * getattr(old.config, multiplier)),
                               (new, (117.943, 83.398))]:
        campaign.config.override(Emulator_ControlMethod=method, MAP_SWIPE_OPTIMIZE=False)
        campaign.update = Mock()
        assert not campaign._map_swipe((0.1, 0.1))
        campaign.device.swipe_vector.assert_not_called()
        assert campaign._map_swipe((2, -1))
        np.testing.assert_allclose(campaign.device.swipe_vector.call_args.args[0], [-2 * distance[0], distance[1]])
        campaign.update.assert_called_once_with(wait_swipe=True)


@pytest.fixture
def d3_sorties():
    campaign = load_stage('d3')
    campaign.config.override(Campaign_Mode='hard')
    campaign.get_oil = Mock(return_value=5000)
    campaign.map_get_info = Mock()
    campaign.lv_reset = Mock()
    campaign.enter_map = Mock()
    campaign.handle_urgent_commission = Mock(return_value=False)
    campaign.handle_story_skip = Mock(return_value=False)
    campaign.auto_search_execute_a_battle = Mock(side_effect=AssertionError('已进入结算，不应继续战斗'))

    return campaign


@pytest.mark.parametrize('change', ['dimmed', 'clear'])
def test_d3_sorties_wait_for_loaded_stage_after_result(d3_sorties, change):
    campaign = d3_sorties

    def stage_frame(icon, x=500, y=300):
        frame = load_image(EVENT_CHECK.file).copy()
        h, w = icon.shape[:2]
        frame[y:y + h, x:x + w] = icon[:, :, None] if icon.ndim == 2 else icon
        return frame

    # 选 D3 时地图仍显示普通难度的 B3，进图前已记录百分比图标的原始颜色。
    percent = np.asarray(TEMPLATE_STAGE_HALF_PERCENT.image)
    h, w = percent.shape[:2]
    area = (500, 300, 500 + w, 300 + h)
    button = Button(area, (), area, name='b3')
    button.load_color(stage_frame(percent))
    campaign.stage_entrance = {'b3': button}
    campaign.ENTRANCE = campaign.campaign_get_entrance('d3')
    if change == 'dimmed':
        returned = stage_frame(percent * 0.62, x=503, y=301)
    else:
        returned = stage_frame(TEMPLATE_STAGE_CLEAR_20240725.image[0])
    assert not button.appear_on(returned)

    # 结算关闭后先过渡黑屏，再出现活动页标识，直至地图入口加载完毕。
    result = load_image(str(Path(__file__).parent / 'fixtures/sortie_flow/multiple_result.png'))
    frames = iter([result, np.zeros_like(result), load_image(EVENT_CHECK.file), returned])

    def screenshot():
        campaign.device.image = next(frames, None)
        assert campaign.device.image is not None, '活动关卡页加载完成后仍未确认连战结束'

    campaign.device.screenshot.side_effect = screenshot
    assert campaign.run_multiple_sorties(2) == 2
    assert campaign.device.screenshot.call_count == 4
    campaign.device.click.assert_called_once_with(MULTIPLE_SORTIES_RESULT_EXIT)
    assert campaign._multiple_sorties_requested == 0


def test_d3_sorties_timeout_does_not_count_unconfirmed_batch(d3_sorties):
    campaign = d3_sorties
    campaign.ENTRANCE = Button((500, 300, 511, 319), (), (500, 300, 511, 319), name='d3')
    campaign.multiple_sorties_result_appear = Mock(return_value=True)
    campaign.appear_then_click = Mock(return_value=False)
    clock = iter(range(1, 101, 3))
    with patch('module.base.timer.time', side_effect=lambda: next(clock)):
        with pytest.raises(GameStuckError, match='连续作战'):
            campaign.run_multiple_sorties(2)
    campaign.device.click.assert_not_called()
    campaign.device.screenshot_interval_set.assert_called_once_with()
    assert campaign._multiple_sorties_requested == 0
    assert not campaign._recovery_map_active
