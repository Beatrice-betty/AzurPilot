from datetime import datetime

from module.config.config_updater import ConfigUpdater
from module.island.walk import ISLAND_WALK_ROUTES, format_walk_rule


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
    assert walks['PearlPort'] == format_walk_rule(ISLAND_WALK_ROUTES['PearlPort'])
    assert updated['IslandFreebie']['IslandFreebie']['VisitOtherIsland']


def test_new_values_survive_update_and_take_priority_over_old_keys():
    saved_time = '2026-12-04 22:30:00'
    old = {
        'IslandPlan': {'IslandWalk': {'DailyPateli': 'jump'}},
        'IslandGeneral': {'IslandWalk': {'DailyPateli': 'left 500'}},
        'IslandAirDrop': {'IslandAirDrop': {'VisitOtherIsland': True}},
        'IslandFreebie': {'IslandFreebie': {'VisitOtherIsland': False, 'NextVisitTime': saved_time}},
        'IslandPearlSell': {'IslandPearlSell': {'SellPrice': 850, 'BuyNextRun': saved_time}},
        'IslandDailyInteract': {'IslandDailyInteract': {'WeeklyPhoto': False}},
    }

    updated = ConfigUpdater().config_update(old)

    assert updated['IslandGeneral']['IslandWalk']['DailyPateli'] == 'left 500'
    assert not updated['IslandFreebie']['IslandFreebie']['VisitOtherIsland']
    assert updated['IslandFreebie']['IslandFreebie']['NextVisitTime'] == datetime.fromisoformat(saved_time)
    assert updated['IslandPearlSell']['IslandPearlSell']['SellPrice'] == 850
    assert updated['IslandPearlSell']['IslandPearlSell']['BuyNextRun'] == datetime.fromisoformat(saved_time)
    assert not updated['IslandDailyInteract']['IslandDailyInteract']['WeeklyPhoto']
