import json
from datetime import datetime

import pytest

from module.api.config_service import ConfigService
from module.api.protocol import ConfigChange
from module.config.config_updater import ConfigUpdater
from module.island.walk import ISLAND_WALK_ROUTES, format_walk_rule
from tests.test_api import fixture


def test_new_island_tasks_are_opt_in_and_preserve_own_supply_defaults():
    updated = ConfigUpdater().config_update({})

    assert not updated['IslandPearlSell']['Scheduler']['Enable']
    assert not updated['IslandDailyInteract']['Scheduler']['Enable']
    assert not updated['IslandFreebie']['IslandFreebie']['VisitOtherIsland']
    assert updated['IslandFreebie']['IslandFreebie']['Share']


def test_routes_and_friend_visit_preference_migrate_from_local_island_config():
    old = {
        'IslandPlan': {'IslandWalk': {'DailyBulaimei': 'right 700, switch, up 900'}},
        'IslandAirDrop': {'IslandAirDrop': {'VisitOtherIsland': True}},
    }

    updated = ConfigUpdater().config_update(old)

    walks = updated['IslandGeneral']['IslandWalk']
    assert walks['DailyBulaimei'] == 'right 700, switch, up 900'
    assert walks['OwnAirDrop'] == format_walk_rule(ISLAND_WALK_ROUTES['OwnAirDrop']) == 'down 1200, left 150'
    assert walks['PearlPort'] == format_walk_rule(ISLAND_WALK_ROUTES['PearlPort'])
    assert updated['IslandFreebie']['IslandFreebie']['VisitOtherIsland']


def test_new_values_survive_update_and_take_priority_over_old_keys():
    saved_time = '2026-12-04 22:30:00'
    old = {
        'IslandPlan': {'IslandWalk': {'DailyPateli': 'jump'}},
        'IslandGeneral': {'IslandWalk': {'DailyPateli': 'left 500', 'OwnAirDrop': 'down-left 800'}},
        'IslandAirDrop': {'IslandAirDrop': {'VisitOtherIsland': True}},
        'IslandFreebie': {'IslandFreebie': {'VisitOtherIsland': False, 'NextVisitTime': saved_time}},
        'IslandPearlSell': {'IslandPearlSell': {'SellPrice': 850, 'BuyNextRun': saved_time}},
        'IslandDailyInteract': {'IslandDailyInteract': {'WeeklyPhoto': False}},
    }

    updated = ConfigUpdater().config_update(old)

    assert updated['IslandGeneral']['IslandWalk']['DailyPateli'] == 'left 500'
    assert updated['IslandGeneral']['IslandWalk']['OwnAirDrop'] == 'down-left 800'
    assert not updated['IslandFreebie']['IslandFreebie']['VisitOtherIsland']
    assert updated['IslandFreebie']['IslandFreebie']['NextVisitTime'] == datetime.fromisoformat(saved_time)
    assert updated['IslandPearlSell']['IslandPearlSell']['SellPrice'] == 850
    assert updated['IslandPearlSell']['IslandPearlSell']['BuyNextRun'] == datetime.fromisoformat(saved_time)
    assert not updated['IslandDailyInteract']['IslandDailyInteract']['WeeklyPhoto']


@pytest.mark.parametrize(('method', 'saved_rule', 'display_rule'), [
    ('MaaTouch', None, 'down 1200, left 150'),
    ('azurpilot_android', '', 'down 1200, left 150'),
    ('MaaTouch', 'down-left 800, right 250', 'down 914, left 114, right 250'),
    ('azurpilot_android', 'down-left 1050', 'down 1200, left 150'),
    ('azurpilot_android', 'down-left 800, right 250', 'down 914, left 114, right 250'),
    ('MaaTouch', 'down-left 100', 'down 114, left 100'),
    ('MaaTouch', 'down-left 20000', 'down 20000, left 2857'),
    ('MaaTouch', 'down 0.8s, right 250', 'down 0.8s, right 250'),
])
def test_webui_shows_own_supply_default_and_converts_explicit_legacy_routes_without_writing(
    tmp_path, method, saved_rule, display_rule,
):
    configs = ConfigService(fixture(tmp_path))
    path = configs.path('testpilot')
    data = configs.read_json(path)
    data['Alas']['Emulator']['ControlMethod'] = method
    data['IslandGeneral']['IslandWalk']['OwnAirDrop'] = saved_rule
    original = json.dumps(data).encode()
    path.write_bytes(original)

    values, _ = configs.read('testpilot')

    assert values['IslandGeneral']['IslandWalk']['OwnAirDrop'] == display_rule
    assert path.read_bytes() == original


def test_configuring_android_keeps_the_project_route_default_until_manually_changed(tmp_path):
    configs = ConfigService(fixture(tmp_path))
    path = configs.path('testpilot')

    initial = configs.get('testpilot')
    assert initial['values']['IslandGeneral']['IslandWalk']['OwnAirDrop'] == 'down 1200, left 150'

    updated = configs.patch('testpilot', initial['revision'], [
        ConfigChange(path='IslandFreebie.IslandFreebie.Share', value=False),
    ])
    assert configs.read_json(path)['IslandGeneral']['IslandWalk']['OwnAirDrop'] == 'down 1200, left 150'

    switched = configs.patch('testpilot', updated['revision'], [
        ConfigChange(path='Alas.Emulator.ControlMethod', value='azurpilot_android'),
    ])
    assert switched['values']['IslandGeneral']['IslandWalk']['OwnAirDrop'] == 'down 1200, left 150'
    assert configs.read_json(path)['IslandGeneral']['IslandWalk']['OwnAirDrop'] == 'down 1200, left 150'

    field = 'IslandGeneral.IslandWalk.OwnAirDrop'
    custom_rule = 'down 1.3s, left 200ms'
    customized = configs.patch('testpilot', switched['revision'], [ConfigChange(path=field, value=custom_rule)])
    assert customized['values']['IslandGeneral']['IslandWalk']['OwnAirDrop'] == custom_rule

    reset = configs.patch('testpilot', customized['revision'], [ConfigChange(path=field, value='')])
    assert reset['values']['IslandGeneral']['IslandWalk']['OwnAirDrop'] == 'down 1200, left 150'
    assert configs.read_json(path)['IslandGeneral']['IslandWalk']['OwnAirDrop'] == ''
