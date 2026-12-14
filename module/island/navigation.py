"""Navigation shared by island tasks that enter the 3D scene."""

from module.base.timer import Timer
from module.island.ui import IslandUI
from module.island.walk import ISLAND_WALK_ROUTES, own_air_drop_rule, parse_walk_rule
from module.island_navigation.assets import (
    AIR_DROP_RUN_AWAY,
    CANT_ACCESS,
    ISLAND_ACCESS_MAP,
    ISLAND_ENTER_JUU_COFFEE,
    ISLAND_JUMP,
    ISLAND_JUU_COFFEE_GOTO_PORT,
    ISLAND_MAP_ASSEMBLY,
    ISLAND_MAP_ASSEMBLY_CHECK,
    ISLAND_MAP_ASSEMBLY_FRIEND_CHECK,
    ISLAND_MAP_CONFIRM,
    ISLAND_MAP_FARM,
    ISLAND_MAP_FARM_CHECK,
    ISLAND_MAP_MINE_FOREST,
    ISLAND_MAP_MINE_FOREST_CHECK,
    ISLAND_MAP_NURSERY,
    ISLAND_MAP_NURSERY_CHECK,
    ISLAND_MAP_PORT,
    ISLAND_MAP_PORT_ALT,
    ISLAND_MAP_PORT_BUSINESS,
    ISLAND_MAP_PORT_BUSINESS_CHECK,
    ISLAND_MAP_PORT_CHECK,
    ISLAND_MAP_PORT_FRIEND_CHECK,
)
from module.logger import logger
from module.ui.assets import ISLAND_GOTO_ISLAND_MAP
from module.ui.page import page_island_manage, page_island_map, page_island_visit
from module.ui_white.assets import BACK_ARROW_WHITE


# A slow map load can take 60 seconds before the arrival controls appear.
ISLAND_TRAVEL_TIMEOUT = 65
ISLAND_TRAVEL_STUCK_TIMEOUT = ISLAND_TRAVEL_TIMEOUT + 5

MAP_DESTINATIONS = {
    'assembly': ((ISLAND_MAP_ASSEMBLY,), ISLAND_MAP_ASSEMBLY_CHECK),
    'farm': ((ISLAND_MAP_FARM,), ISLAND_MAP_FARM_CHECK),
    'mine_forest': ((ISLAND_MAP_MINE_FOREST,), ISLAND_MAP_MINE_FOREST_CHECK),
    'nursery': ((ISLAND_MAP_NURSERY,), ISLAND_MAP_NURSERY_CHECK),
    'port': ((ISLAND_MAP_PORT, ISLAND_MAP_PORT_ALT), ISLAND_MAP_PORT_CHECK),
    'port_business': ((ISLAND_MAP_PORT_BUSINESS,), ISLAND_MAP_PORT_BUSINESS_CHECK),
}
FRIEND_MAP_DESTINATIONS = {
    'assembly': ISLAND_MAP_ASSEMBLY_FRIEND_CHECK,
    'port': ISLAND_MAP_PORT_FRIEND_CHECK,
}
JOYSTICK_CENTER = (218, 507)
JOYSTICK_DIRECTIONS = {
    'up': (218, 441),
    'down': (218, 572),
    'left': (152, 507),
    'right': (282, 507),
}


class IslandNavigation(IslandUI):
    _visiting_friend = False

    def is_in_friend_island(self):
        return self.appear(ISLAND_ACCESS_MAP, offset=(20, 20)) and self.appear(
            AIR_DROP_RUN_AWAY, offset=(20, 20)
        )

    def _handle_travel_popup(self):
        # The white map transition can look like the fallback reward band.
        if not self.handle_island_get_items(allow_white_band=False):
            self.handle_island_level_up()

    def _travel_stuck_timeout(self):
        return self.device.stuck_timeout_override(
            image_stuck=ISLAND_TRAVEL_STUCK_TIMEOUT, short_wait=ISLAND_TRAVEL_STUCK_TIMEOUT,
        )

    def check_visit_friend_island(self, visit_button):
        """Open a friend island and wait for its controls to stabilize.

        Pages:
            in: page_island_visit (friend list or ranking)
            out: Friend island scene
        """
        if not self.is_in_friend_island():
            self.device.click(visit_button)
        loaded = Timer(1, count=2)
        with self._travel_stuck_timeout():
            for _ in self.loop(timeout=Timer(ISLAND_TRAVEL_TIMEOUT), skip_first=False):
                if self.is_in_friend_island():
                    # The controls can flash briefly between the two loading screens.
                    if loaded.start().reached():
                        self._visiting_friend = True
                        self.device.stuck_record_clear()
                        return True
                    continue
                loaded.clear()
                if self.appear(CANT_ACCESS, offset=(20, 20)):
                    logger.info('好友岛屿当前无法拜访')
                    return False
                self._handle_travel_popup()
        logger.warning('拜访好友岛屿超时')
        return False

    def exit_friend_island(self):
        """Leave a visited island once the home scene or visit list is visible.

        Pages:
            in: Friend island scene or map
            out: page_island, page_island_visit, or page_island_manage
        """
        with self._travel_stuck_timeout():
            for _ in self.loop(timeout=Timer(ISLAND_TRAVEL_TIMEOUT), skip_first=False):
                if self.is_in_friend_island():
                    self.appear_then_click(AIR_DROP_RUN_AWAY, offset=(20, 20), interval=3)
                    continue
                if self.ui_page_appear(page_island_map):
                    self.appear_then_click(BACK_ARROW_WHITE, offset=(20, 20), interval=3)
                    continue
                if self.appear(ISLAND_GOTO_ISLAND_MAP, offset=(20, 20)) or self.ui_page_appear(
                    page_island_visit
                ) or self.ui_page_appear(page_island_manage):
                    self._visiting_friend = False
                    self.device.stuck_record_clear()
                    return True
                self._handle_travel_popup()
        logger.warning('退出好友岛屿超时')
        return False

    def island_map_goto(self, destination):
        """Travel to a named location, returning once the scene has loaded.

        Pages:
            in: page_island, page_island_map, or friend island scene
            out: page_island or friend island scene
        """
        buttons, location_check = MAP_DESTINATIONS[destination]
        visiting = self._visiting_friend or self.is_in_friend_island()
        if visiting:
            location_check = FRIEND_MAP_DESTINATIONS[destination]
            self._visiting_friend = True
            for _ in self.loop(timeout=20, skip_first=False):
                if self.ui_page_appear(page_island_map):
                    break
                if self.is_in_friend_island():
                    self.appear_then_click(ISLAND_ACCESS_MAP, offset=(20, 20), interval=3)
            else:
                logger.warning('进入好友岛屿地图超时')
                return False
        else:
            self.ui_ensure(page_island_map)

        selected = False
        for _ in self.loop(timeout=20, skip_first=False):
            if selected and self.appear(location_check, offset=(20, 20)):
                if self.appear_then_click(ISLAND_MAP_CONFIRM, interval=2):
                    break
                continue
            if not self.ui_page_appear(page_island_map):
                continue
            for button in buttons:
                if self.appear_then_click(button, interval=2):
                    selected = True
                    break
        else:
            logger.warning(f'选择岛屿地图目的地超时: {destination}')
            return False

        retry = Timer(10).start()
        loaded = Timer(1, count=2)
        with self._travel_stuck_timeout():
            for _ in self.loop(timeout=Timer(ISLAND_TRAVEL_TIMEOUT), skip_first=False):
                if self.ui_page_appear(page_island_map):
                    if not retry.reached() and self.appear(location_check, offset=(20, 20)):
                        self.appear_then_click(ISLAND_MAP_CONFIRM, interval=2)
                    loaded.clear()
                    continue
                arrived = self.is_in_friend_island() if visiting else self.appear(
                    ISLAND_GOTO_ISLAND_MAP, offset=(20, 20)
                )
                if arrived:
                    if loaded.start().reached():
                        self.device.stuck_record_clear()
                        logger.attr('岛屿地图目的地', destination)
                        return True
                    continue
                loaded.clear()
                self._handle_travel_popup()
        logger.warning(f'到达岛屿地图目的地超时: {destination}')
        return False

    def island_move(self, direction, hold_time):
        self.device.island_swipe_hold(JOYSTICK_CENTER, JOYSTICK_DIRECTIONS[direction], hold_time)

    def island_walk_steps(self, route):
        default = ISLAND_WALK_ROUTES[route]
        rule = self.config.cross_get(f'IslandGeneral.IslandWalk.{route}', default='')
        if route == 'OwnAirDrop' and rule:
            rule = own_air_drop_rule(rule)
        if not rule:
            return default
        steps = parse_walk_rule(rule)
        if steps is not None:
            return steps
        logger.warning(f'岛屿走位规则 {route} 无效，使用默认路线')
        return default

    def island_walk_composite_durations(self, route, count):
        """Use custom durations only when the directions of a pickup route match."""
        default = ISLAND_WALK_ROUTES[route]
        steps = self.island_walk_steps(route)
        if len(steps) != count or [direction for direction, _ in steps] != [
            direction for direction, _ in default
        ]:
            logger.warning(f'岛屿走位规则 {route} 的步数或方向有误，使用默认补滑路线')
            steps = default
        return [hold_time for _, hold_time in steps]

    def island_walk_switch_restaurant(self):
        """Wait for the interior exit prompt before continuing the delivery route."""
        self.interval_clear(ISLAND_ENTER_JUU_COFFEE)
        for _ in self.loop(timeout=25, skip_first=False):
            if self.appear(ISLAND_JUU_COFFEE_GOTO_PORT, offset=(20, 20), similarity=0.9):
                return True
            self.appear_then_click(
                ISLAND_ENTER_JUU_COFFEE, offset=(20, 20), similarity=0.9, interval=3
            )
        logger.warning('进入啾咖啡超时，停止本条岛屿走位')
        return False

    def island_walk_route(self, route):
        for direction, hold_time in self.island_walk_steps(route):
            if direction == 'jump':
                self.device.click(ISLAND_JUMP)
            elif direction == 'switch':
                if not self.island_walk_switch_restaurant():
                    return False
            else:
                self.island_move(direction, hold_time)
        return True
