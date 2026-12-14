"""Run a configured island walk from its regular starting point."""

from module.config.config import AzurLaneConfig
from module.device.device import Device
from module.island.daily_interact import BUSINESS_DELIVERY_STOPS, JUU_EXPRESS_STOPS
from module.island.freebie import IslandFreebie
from module.island.walk import ISLAND_WALK_ROUTES
from module.logger import logger
from module.runtime.preview import set_task
from module.ui.page import page_island, page_island_manage, page_island_map, page_island_visit
from module.ui_white.assets import BACK_ARROW_WHITE


ROUTE_DESTINATIONS = {
    route: destination
    for _, destination, route, _, _ in (*JUU_EXPRESS_STOPS, *BUSINESS_DELIVERY_STOPS)
}
ROUTE_DESTINATIONS.update(DailyMorningdewFarm='farm', PearlAssembly='assembly', PearlPort='port')
FRIEND_ROUTES = frozenset(('AirDrop', 'AirDropRetry'))


class IslandWalkPlayback(IslandFreebie):
    def run(self, route):
        logger.hr('岛屿走位播放', level=1)
        logger.attr('走位规则', route)
        if route != 'OwnAirDrop' and route not in ROUTE_DESTINATIONS and route not in FRIEND_ROUTES:
            logger.warning(f'没有为走位规则 {route} 设置出发位置')
            return False
        self.device.screenshot()
        if not self._prepare_from_current_scene():
            return False

        if route == 'OwnAirDrop':
            walked = self._play_own_freebie_route()
        elif route in FRIEND_ROUTES:
            walked = self._play_friend_route(route)
        else:
            self.ui_ensure(page_island, recover_unknown=False)
            if not self.island_map_goto(ROUTE_DESTINATIONS[route]):
                logger.warning(f'无法到达走位起点 {route}')
                return False
            walked = self.island_walk_route(route)
        if walked:
            logger.info(f'走位播放完成 · {route}')
        else:
            logger.warning(f'走位播放中断 · {route}')
        return walked

    def _prepare_from_current_scene(self):
        if self.ui_page_appear(page_island_map):
            for _ in self.loop(timeout=10, skip_first=True):
                if self.ui_page_appear(page_island_map):
                    self.appear_then_click(BACK_ARROW_WHITE, offset=(20, 20), interval=2)
                    continue
                if self.is_in_friend_island() or self.ui_page_appear(page_island):
                    break
            else:
                logger.warning('关闭当前岛屿地图超时')
                return False
        # Re-enter a friend's island to start at its spawn even on a replay.
        return not self.is_in_friend_island() or self.exit_friend_island()

    def _play_own_freebie_route(self):
        self.ui_ensure(page_island_manage, recover_unknown=False)
        if not self.freebie_move_to():
            return False
        return self.island_walk_route('OwnAirDrop')

    def _play_friend_route(self, route):
        self.ui_ensure(page_island_visit, recover_unknown=False)
        if not self._find_friend_freebie():
            logger.warning('未找到可以访问的好友补给岛')
            return False
        if not self.island_walk_route('AirDrop'):
            return False
        if route == 'AirDropRetry':
            durations = self.island_walk_composite_durations(route, 3)
            for (direction, _), duration in zip(ISLAND_WALK_ROUTES[route], durations):
                self.island_move(direction, duration)
        return True


def run_island_walk(config_name, route):
    set_task('IslandWalkPlayback')
    config = AzurLaneConfig(config_name)
    device = Device(config=config, auto_start_emulator=False)
    return IslandWalkPlayback(config=config, device=device).run(route)
