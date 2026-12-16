"""「致我的主角」的关卡导航、剧情分流和地图拖动回归。"""

from contextlib import nullcontext
from unittest.mock import Mock, call, patch

import numpy as np
import pytest

from module.base.button import Button
from module.campaign.run import CampaignRun
from module.config.config import AzurLaneConfig
from module.eventstory.eventstory import EventStory
from module.eventstory.eventstory_20261124 import EventStory20261124
from module.eventstory.eventstory_base import EventStoryBase
from module.template.assets import TEMPLATE_STAGE_CLEAR_20240725, TEMPLATE_STAGE_HALF_PERCENT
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


@pytest.mark.parametrize('server', ['cn', 'en', 'jp', 'tw'])
def test_story_dispatch_with_previous_coalition_selected(server):
    class StoryConfig(AzurLaneConfig):
        SERVER = server

    config = StoryConfig('template')
    config.data['Coalition'] = {'Campaign': {'Event': 'coalition_20261124'}}
    config.data['Event'] = {'Campaign': {'Event': 'event_20261022_cn' if server == 'tw' else EVENT}}
    runner = EventStory(config=config, device=Mock())
    with patch.object(EventStoryBase, 'run', autospec=True) as run:
        runner.run()
    run.assert_called_once()
    story = run.call_args.args[0]
    if server == 'tw':
        assert isinstance(story, EventStory20261124)
    else:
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


@pytest.mark.parametrize('template', [TEMPLATE_STAGE_CLEAR_20240725, TEMPLATE_STAGE_HALF_PERCENT])
def test_mode_switch_reuses_ocr_icon_and_rejects_blank_screen(template):
    campaign = load_stage('d3')
    campaign.stat = Mock()
    campaign.stat.new.return_value = nullcontext()
    campaign.is_in_map = Mock(return_value=True)
    for image in template.image if template.is_gif else [template.image]:
        icon = np.asarray(image)
        if icon.ndim == 2:
            icon = np.repeat(icon[:, :, None], 3, axis=2)
        h, w = icon.shape[:2]
        screen = np.zeros((720, 1280, 3), dtype=np.uint8)
        screen[300:300 + h, 500:500 + w] = icon
        area = (500, 300, 500 + w, 300 + h)
        button = Button(area, (), area, name='b3')
        button.load_color(screen)
        campaign.stage_entrance = {'b3': button}
        assert campaign.campaign_get_entrance('d3') is button
        # 已在海图时跳过准备页，仍须为结算返回保留同一个入口。
        assert not campaign.enter_map(button, mode='hard')
        offset = campaign.stage_entrance_offset
        campaign.device.image = np.zeros_like(screen)
        assert not campaign.appear(button, offset=offset)
        campaign.device.image[301:301 + h, 503:503 + w] = icon * 0.62
        assert not button.appear_on(campaign.device.image, threshold=30)
        assert campaign.appear(button, offset=offset)
        assert button.button[:2] == (503, 301)
