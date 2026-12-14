from datetime import timedelta

from module.base.button import Button
from module.base.timer import Timer
from module.config.time_source import now as current_time
from module.config.utils import get_server_next_update
from module.exception import GameStuckError
from module.handler.assets import STORY_SKIP
from module.island.assets import (
    ISLAND_FREEBIE_AVAILABLE,
    ISLAND_FREEBIE_CLAIM,
    ISLAND_FREEBIE_COOLDOWN,
    ISLAND_FREEBIE_RECEIVE,
    ISLAND_FREEBIE_SHARE,
    ISLAND_FREEBIE_SHARE_ALL,
    ISLAND_FREEBIE_SHARE_BACK,
    ISLAND_FREEBIE_UNAVAILABLE,
)
from module.island.navigation import IslandNavigation
from module.island_freebie_visit.assets import (
    ISLAND_AIR_DROP_ALREADY_GETTED,
    OCR_AIR_DROP,
    TEMPLATE_AIR_DROP,
    VISIT_SCROLL_AREA,
)
from module.logger import logger
from module.ocr.ocr import DigitCounter
from module.ui.assets import ISLAND_PHONE_GOTO_ISLAND
from module.ui.page import page_island, page_island_manage, page_island_phone, page_island_visit
from module.ui.scroll import Scroll

FRIEND_FREEBIE_SEARCH = (650, 90, 732, 660)
FRIEND_FREEBIE_SCROLL = (500, 90, 630, 660)
FRIEND_FREEBIE_SCROLL_STOP = Button(
    area=FRIEND_FREEBIE_SCROLL, button=FRIEND_FREEBIE_SCROLL, color=(), name='FRIEND_FREEBIE_SCROLL_STOP'
)
FRIEND_FREEBIE_BUBBLE = Button(
    area=(800, 378, 1025, 408), button=(795, 374, 1029, 412), color=(), name='FRIEND_FREEBIE_BUBBLE'
)
FRIEND_FREEBIE_COOLDOWN = timedelta(hours=5)
FRIEND_FREEBIE_MAX_SWIPES = 15


class IslandFreebie(IslandNavigation):
    def island_freebie_notice_appear(self):
        """
        Returns:
            bool: If appear.

        Page:
            in: page_island_manage
        """
        for _ in self.loop(timeout=5):
            if self.match_template_color(ISLAND_FREEBIE_AVAILABLE, offset=(20, 20)):
                return True
            if self.match_template_color(ISLAND_FREEBIE_UNAVAILABLE, offset=(20, 20)):
                return False
        return False

    def freebie_move_to(self):
        """Follow the management shortcut even when its notice is grey.

        Pages:
            in: page_island_manage
            out: page_island
        """
        ISLAND_FREEBIE_AVAILABLE.clear_offset()
        ISLAND_PHONE_GOTO_ISLAND.clear_offset()
        shortcut_retry = Timer(3)
        phone_retry = Timer(3)
        tapped_shortcut = False
        for _ in self.loop(timeout=30, skip_first=False):
            if self.ui_page_appear(page_island_manage):
                if shortcut_retry.reached_and_reset():
                    self.device.click(ISLAND_FREEBIE_AVAILABLE)
                    tapped_shortcut = True
                continue

            if not tapped_shortcut:
                continue
            if self.ui_page_appear(page_island_phone):
                if phone_retry.reached_and_reset():
                    self.device.click(ISLAND_PHONE_GOTO_ISLAND)
                continue
            if self.ui_page_appear(page_island):
                logger.info('Moved to location of freebie')
                return True
        logger.warning('Failed to move to location of freebie after 30 seconds')
        return False

    def freebie_claim(self):
        if not self.appear(ISLAND_FREEBIE_CLAIM, offset=(20, 20)):
            logger.warning('No freebie claim button')
            return False
        retry_wait = Timer(3, count=5).reset()
        for _ in self.loop(timeout=30):
            if self.appear_then_click(ISLAND_FREEBIE_CLAIM, offset=(20, 20), interval=3):
                continue

            if self.appear(ISLAND_FREEBIE_COOLDOWN, offset=(20, 20)):
                logger.info('Claimed freebie')
                return True
            elif self.ui_page_appear(page_island_phone):
                logger.info('Misclicked into page_island_phone, go back')
                self.ui_goto(page_island)
                continue
            elif retry_wait.reached_and_reset():
                self.device.click(STORY_SKIP)
                continue
        else:
            logger.warning('Failed to claim freebie after 30 seconds')
            return False

    def freebie_receive(self):
        if not self.island_walk_route('OwnAirDrop'):
            logger.warning('Own-island freebie walk did not finish')
            return False
        self.device.screenshot()
        if not self.appear(ISLAND_FREEBIE_RECEIVE, offset=(20, 20)):
            logger.warning('Failed to receive freebie')
            return False
        confirm_timer = Timer(3, count=5).reset()
        for _ in self.loop(timeout=30, skip_first=True):
            if self.appear_then_click(ISLAND_FREEBIE_RECEIVE, offset=(20, 20), interval=3):
                confirm_timer.reset()
                continue

            if self.handle_island_additional():
                confirm_timer.reset()
                continue

            # End
            if self.appear(ISLAND_FREEBIE_SHARE, offset=(20, 20)):
                if confirm_timer.reached():
                    logger.info('Received freebie')
                    return True
        else:
            logger.warning('Failed to receive freebie after 30 seconds')
            return False

    def freebie_share(self):
        if not self.appear(ISLAND_FREEBIE_SHARE, offset=(20, 20)):
            logger.warning('No freebie share button')
            return False

        for _ in self.loop(timeout=30, skip_first=False):
            if self.appear_then_click(ISLAND_FREEBIE_SHARE, offset=(20, 20), interval=3):
                continue
            if self.appear_then_click(ISLAND_FREEBIE_SHARE_ALL, offset=(20, 20), interval=3):
                break
        else:
            logger.warning('Failed to open freebie share page after 30 seconds')
            return False

        for _ in self.loop(timeout=30, skip_first=False):
            if self.appear_then_click(ISLAND_FREEBIE_SHARE_BACK, offset=(20, 20), interval=3):
                continue
            if self.ui_page_appear(page_island):
                logger.info('Shared freebie')
                return True
        else:
            logger.warning('Failed to leave freebie share page after 30 seconds')
            return False

    def _read_friend_freebie_attempts(self):
        self.ui_ensure(page_island_visit)
        counter = DigitCounter(OCR_AIR_DROP, letter=(150, 150, 150), threshold=80, name='FriendFreebieAttempts')
        previous = None
        for image in self.loop(timeout=8, skip_first=False):
            if not self.ui_page_appear(page_island_visit):
                continue
            available, _, total = counter.ocr(image)
            if total <= 0:
                previous = None
                continue
            reading = (available, total)
            if previous == reading:
                return available
            previous = reading
        logger.warning('Could not read remaining friend freebie attempts')
        return None

    def _friend_freebie_buttons(self):
        image = self.image_crop(FRIEND_FREEBIE_SEARCH, copy=False)
        icons = TEMPLATE_AIR_DROP.match_multi(image, similarity=0.85, threshold=5)
        for icon in sorted(icons, key=lambda button: button.area[1]):
            # The visit button is in the same row as the gift icon.
            x = FRIEND_FREEBIE_SEARCH[0] + icon.area[0] + 225
            y = FRIEND_FREEBIE_SEARCH[1] + icon.area[1] + 25
            area = (x, y, x + 73, y + 24)
            if area[3] <= VISIT_SCROLL_AREA.area[3]:
                yield Button(area=area, button=area, color=(), name=f'FRIEND_FREEBIE_VISIT_{y}')

    def _find_friend_freebie(self):
        scroll = Scroll(VISIT_SCROLL_AREA, color=(255, 255, 255))
        for page in range(FRIEND_FREEBIE_MAX_SWIPES + 1):
            self.device.screenshot()
            if not self.ui_page_appear(page_island_visit):
                logger.warning('Lost the island visit list while searching for friend freebies')
                return False
            for button in self._friend_freebie_buttons():
                if self.check_visit_friend_island(button):
                    return True
                if not self.ui_page_appear(page_island_visit):
                    logger.warning('Could not return to the visit list after a failed visit')
                    return False
            if page == FRIEND_FREEBIE_MAX_SWIPES or (scroll.appear(self) and scroll.at_bottom(self)):
                break
            self.device.swipe_vector((0, -480), box=FRIEND_FREEBIE_SCROLL, name='FriendFreebieList')
            self.device.click(FRIEND_FREEBIE_SCROLL_STOP)
            self.device.click_record_clear()
        logger.info('No accessible island with a shared freebie found')
        return False

    def _receive_friend_freebie(self):
        clicks = 0
        reward_closed = False
        click_timer = Timer(2)
        for _ in self.loop(timeout=8, skip_first=False):
            if clicks and self.handle_island_get_items():
                reward_closed = True
                continue
            if not self.is_in_friend_island():
                continue
            if reward_closed or (clicks and self.appear(ISLAND_AIR_DROP_ALREADY_GETTED, offset=200)):
                return True
            if self.appear(ISLAND_FREEBIE_SHARE, offset=(30, 30)):
                return False
            # A white supply bubble is recognizable across languages on the friend island.
            # Inspect every frame before clicking because the reward replaces the bubble.
            bubble = self.image_crop(FRIEND_FREEBIE_BUBBLE.area, copy=False)
            if clicks < 2 and (bubble.min(axis=2) > 235).mean() > 0.6 and click_timer.reached():
                self.device.click(FRIEND_FREEBIE_BUBBLE)
                click_timer.reset()
                clicks += 1
        logger.warning('Shared freebie was not confirmed at the current position')
        return False

    def _collect_friend_freebie(self):
        self.island_walk_route('AirDrop')
        if self._receive_friend_freebie():
            return
        durations = self.island_walk_composite_durations('AirDropRetry', 3)
        for direction, duration in zip(('up', 'right', 'down'), durations):
            if not self.is_in_friend_island():
                return
            self.island_move(direction, duration)
            if self._receive_friend_freebie():
                return

    def _visit_available_freebies(self):
        """Return whether the daily friend freebie quota is exhausted."""
        remaining = self._read_friend_freebie_attempts()
        if not remaining:
            return remaining == 0
        for _ in range(remaining):
            if not self._find_friend_freebie():
                return False
            try:
                self._collect_friend_freebie()
            finally:
                if not self.exit_friend_island():
                    raise GameStuckError('Could not leave a friend island after checking for a freebie')
            updated = self._read_friend_freebie_attempts()
            if updated is None or updated >= remaining:
                logger.warning('Friend freebie attempt did not decrease; deferring another visit')
                return False
            logger.attr('Friend freebie attempts remaining', updated)
            if updated == 0:
                return True
            remaining = updated
        return False

    def _schedule_friend_freebies(self):
        next_visit = self.config.IslandFreebie_NextVisitTime
        if next_visit <= current_time():
            exhausted = self._visit_available_freebies()
            now = current_time()
            reset = get_server_next_update('00:00')
            last_attempt = reset - timedelta(hours=1)
            if exhausted or now >= last_attempt:
                next_visit = reset + timedelta(hours=1)
            else:
                next_visit = min(now + FRIEND_FREEBIE_COOLDOWN, last_attempt)
            next_visit = next_visit.replace(microsecond=0)
            self.config.IslandFreebie_NextVisitTime = next_visit
        self.config.task_delay(server_update=True, target=next_visit)

    def run(self):
        self.ui_ensure(page_island_manage)

        if not self.freebie_move_to():
            raise GameStuckError('Failed to move to location of freebie after 30 seconds')
        self.freebie_claim()
        self.freebie_receive()
        if self.config.IslandFreebie_Share:
            self.freebie_share()

        if self.config.IslandFreebie_VisitOtherIsland:
            server = self.config.SERVER
            if server in ('cn', 'en'):
                self._schedule_friend_freebies()
                return
            logger.warning(f'Friend island visit controls are unavailable on the {server} server')
        self.config.task_delay(server_update=True)
