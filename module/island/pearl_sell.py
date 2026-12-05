"""岛屿珍珠交易，按服务器时间调度采购、出售和价格刷新。"""

from datetime import timedelta

from module.base.button import Button
from module.base.timer import Timer
from module.config.time_source import now as current_time
from module.config.utils import server_time_offset
from module.exception import GameStuckError
from module.island.navigation import IslandNavigation
from module.island_handler.assets import (
    ISLAND_SHOP_BUY_AMOUNT_MINUS_ONE,
    ISLAND_SHOP_BUY_AMOUNT_MINUS_TEN,
    ISLAND_SHOP_BUY_AMOUNT_PLUS_ONE,
    ISLAND_SHOP_BUY_AMOUNT_PLUS_TEN,
)
from module.island_pearl_sell.assets import (
    ISLAND_PEARL_FRIEND_RANK_TAB,
    ISLAND_PEARL_SHOP_BUY_CHECK,
    ISLAND_PEARL_SHOP_BUY_ENTER,
    ISLAND_PEARL_SHOP_FRIEND_ENTER,
    ISLAND_PEARL_SHOP_SELL_CHECK,
    ISLAND_PEARL_SHOP_SELL_ENTER,
    ISLAND_PEARL_TRADE,
    ISLAND_PEARL_TRADE_BUY_CONFIRM,
    ISLAND_PEARL_TRADE_SELL_CONFIRM,
    OCR_ISLAND_PEARL_CURRENT_COUNT,
    OCR_ISLAND_PEARL_PRICE,
    OCR_ISLAND_PEARL_TRADE_COUNT,
    OCR_ISLAND_PEARL_WEEKLY_PURCHASE,
    TEMPLATE_ISLAND_PEARL_RANK_VISIT,
)
from module.logger import logger
from module.ocr.ocr import Digit, Ocr
from module.ui.page import page_island, page_island_manage, page_island_visit
from module.ui_white.assets import BACK_ARROW_WHITE


class PearlDigit(Digit):
    """游戏的圆形数字 0 有时识别为 O 或 o，例如交易弹窗的初始数量。"""

    def after_process(self, result):
        return super().after_process(result.replace('O', '0').replace('o', '0'))


class IslandPearlSell(IslandNavigation):
    """检查本岛与好友岛价格，达到阈值时采购或售卖珍珠。"""

    WEEKLY_TRADE_WEEKDAY = 1  # 服务器周二
    WEEKLY_TRADE_HOUR = 1
    DAILY_REFRESH_HOUR = 3
    WEEKLY_PURCHASE_QUOTA = 200
    PRICE_MIN, PRICE_MAX = 200, 1000
    CURRENT_COUNT_WIDTH = 128
    RANK_SEARCH_AREA = (1030, 204, 1105, 534)
    RANK_PRICE_OFFSET = (-192, 4, -220, -2)
    RANK_SWIPE_AREA = (785, 210, 918, 529)
    RANK_SWIPE_LIMIT = 10

    def run(self):
        """按计划运行交易，或进入本岛售卖商店刷新价格。

        Pages:
            in: 任意页面
            out: 本岛场景
        """
        logger.hr('岛屿珍珠交易', level=1)
        config = self.config
        if config.SERVER not in ('cn', 'en'):
            logger.warning(f'[岛屿-珍珠] {config.SERVER} 服缺少珍珠商店识别资源，跳过交易')
            config.task_delay(server_update=True)
            return

        now = current_time().replace(microsecond=0)
        trade_due = now >= config.IslandPearlSell_NextPearlTradeTime
        if not trade_due and not config.IslandPearlSell_DailyPriceRefresh:
            config.task_delay(target=config.IslandPearlSell_NextPearlTradeTime)
            return

        self.ui_ensure(page_island)
        if trade_due:
            next_week = self.next_weekly_trade(now)
            tomorrow = self.next_daily_time(now, self.WEEKLY_TRADE_HOUR)
            if now >= config.IslandPearlSell_BuyNextRun:
                purchased = self.run_buy_phase()
                config.IslandPearlSell_BuyNextRun = next_week if purchased else min(tomorrow, next_week)

            sold = self.run_sell_phase()
            sell_due = next_week if sold else min(tomorrow, next_week)
            config.IslandPearlSell_NextPearlTradeTime = min(sell_due, config.IslandPearlSell_BuyNextRun)
        else:
            logger.info('[岛屿-珍珠] 刷新本岛价格')
            if self.goto_pearl_shop('sell'):
                self.leave_pearl_shop()
            else:
                logger.warning('[岛屿-珍珠] 价格刷新失败，本轮稍后重试')
                config.task_delay(target=min(
                    now + timedelta(minutes=30), config.IslandPearlSell_NextPearlTradeTime,
                ))
                return

        next_run = config.IslandPearlSell_NextPearlTradeTime
        if config.IslandPearlSell_DailyPriceRefresh:
            next_run = min(next_run, self.next_daily_time(now, self.DAILY_REFRESH_HOUR))
        config.task_delay(target=next_run)

    def run_buy_phase(self):
        """根据采购限价采购本周剩余配额。"""
        logger.hr('珍珠采购', level=2)
        limit = self.config.IslandPearlSell_BuyPrice
        # 先看本岛售卖价。港口的采购价为售卖价的 1.1 倍。
        if not self.goto_pearl_shop('sell'):
            self.leave_pearl_shop()
            return False
        home_price = self.ocr_pearl_price('sell')
        if home_price is None:
            self.leave_pearl_shop()
            return False

        if home_price > limit:
            if not self.visit_friend_by_rank('buy', limit):
                self.leave_pearl_shop()
                return False
        else:
            self.leave_pearl_shop()

        try:
            if not self.goto_pearl_shop('buy'):
                return False
            price = self.ocr_pearl_price('buy')
            if price is None or price * 10 > limit * 11:
                logger.warning(f'[岛屿-珍珠] 港口采购价 {price} 未通过阈值复核，稍后重试')
                return False
            available = self.ocr_weekly_purchase_count()
            if available is None:
                return False
            if available == 0:
                logger.info('[岛屿-珍珠] 本周采购配额已用完')
                return True
            if not self.trade_pearl('buy', available):
                return False
            remaining = self.ocr_weekly_purchase_count()
            if remaining != 0:
                logger.warning(f'[岛屿-珍珠] 采购后剩余配额 {remaining}，稍后重试')
            return remaining == 0
        finally:
            self.leave_pearl_shop()

    def run_sell_phase(self):
        """达到售价时卖出持有的珍珠，复核访客岛价格和剩余库存。"""
        logger.hr('珍珠售卖', level=2)
        limit = self.config.IslandPearlSell_SellPrice
        if not self.goto_pearl_shop('sell'):
            self.leave_pearl_shop()
            return False
        try:
            count = self.ocr_current_pearl_count()
            if count is None:
                return False
            if count == 0:
                return True
            price = self.ocr_pearl_price('sell')
            if price is None:
                return False

            if price < limit:
                if not self.visit_friend_by_rank('sell', limit):
                    return False
                if not self.goto_pearl_shop('sell', use_map=False):
                    return False
                price = self.ocr_pearl_price('sell')
                if price is None or price < limit:
                    logger.warning(f'[岛屿-珍珠] 好友岛售价 {price} 未通过阈值复核，稍后重试')
                    return False
                count = self.ocr_current_pearl_count()
            return self.sell_all_current_pearls(count)
        finally:
            self.leave_pearl_shop()

    def goto_pearl_shop(self, action, use_map=True):
        """通过集会所或港口的 NPC 进入对应商店。

        Pages:
            in: 本岛或好友岛场景
            out: 售卖商店或采购商店
        """
        if action == 'sell':
            destination, route = 'assembly', 'PearlAssembly'
            enter, check = ISLAND_PEARL_SHOP_SELL_ENTER, ISLAND_PEARL_SHOP_SELL_CHECK
        else:
            destination, route = 'port', 'PearlPort'
            enter, check = ISLAND_PEARL_SHOP_BUY_ENTER, ISLAND_PEARL_SHOP_BUY_CHECK

        if use_map and not self.island_map_goto(destination):
            return False
        if not self.island_walk_route(route):
            return False
        prompts = (enter,)
        offset = (20, 20)
        if self._visiting_friend:
            if self.config.SERVER == 'en':
                # The visit controls change the height of the interaction prompt.
                offset = (40, 65)
                if action == 'buy':
                    prompts = (enter, ISLAND_PEARL_SHOP_SELL_ENTER)
            else:
                prompts = (ISLAND_PEARL_SHOP_FRIEND_ENTER,)
        for _ in self.loop(timeout=15, skip_first=False):
            if self.appear(check, offset=(20, 20)):
                return True
            if any(self.appear_then_click(prompt, offset=offset, interval=2) for prompt in prompts):
                continue
            if self.ui_additional(get_ship=False):
                continue
        logger.warning(f'[岛屿-珍珠] 进入商店超时: {check.name}')
        return False

    def leave_pearl_shop(self):
        """确认回到岛屿场景，必要时从好友岛返回本岛。

        Pages:
            in: 珍珠商店、地图或岛屿场景
            out: page_island、page_island_visit 或 page_island_manage
        """
        for _ in self.loop(timeout=12, skip_first=False):
            if self.is_in_friend_island():
                if self.exit_friend_island():
                    return
                raise GameStuckError('珍珠交易后退出好友岛超时')
            if any(self.ui_page_appear(page) for page in (page_island, page_island_visit, page_island_manage)):
                self._visiting_friend = False
                return
            if self.handle_island_additional() or self.handle_popup_cancel('PEARL_TRADE'):
                continue
            if self.appear_then_click(BACK_ARROW_WHITE, offset=(20, 20), interval=2):
                continue
            if self.ui_additional(get_ship=False):
                continue
        raise GameStuckError('退出珍珠商店后未识别到岛屿场景')

    def visit_friend_by_rank(self, action, limit):
        """在好友排行榜中找出满足阈值的目标并前往。"""
        for _ in self.loop(timeout=10, skip_first=False):
            if self.appear_then_click(ISLAND_PEARL_FRIEND_RANK_TAB, offset=(20, 20), interval=2):
                break
            if self.ui_additional(get_ship=False):
                continue
        else:
            logger.warning('[岛屿-珍珠] 好友排名页签无法打开')
            return False

        if not self.wait_rank_rows(timeout=8):
            return False
        if action == 'buy':
            for _ in range(self.RANK_SWIPE_LIMIT):
                self.device.swipe_vector(
                    vector=(0, -450), box=self.RANK_SWIPE_AREA, name='PearlRankSwipe',
                )
            if not self.wait_rank_rows(timeout=8):
                return False

        candidates = self.find_rank_visit_candidates(skip_first=True)
        if action == 'buy':
            valid = [row for row in candidates if row['price'] <= limit]
            target = min(valid, key=lambda row: row['price'], default=None)
        else:
            valid = [row for row in candidates if row['price'] >= limit]
            target = max(valid, key=lambda row: row['price'], default=None)
        if target is None:
            logger.info(f'[岛屿-珍珠] 排行榜没有达到阈值 {limit} 的价格')
            return False
        logger.attr('好友珍珠价格', target['price'])
        return self.check_visit_friend_island(target['visit_button'])

    def wait_rank_rows(self, timeout):
        """等待拜访按钮出现并稳定下来，再读取同一画面的价格。"""
        stable = Timer(0.6, count=2).start()
        previous = []
        for _ in self.loop(timeout=timeout, skip_first=False):
            if self.ui_additional(get_ship=False):
                previous = []
                stable.reset()
                continue
            rows = [button.area for button in self.rank_visit_buttons()]
            if rows and rows == previous:
                if stable.reached():
                    return True
            else:
                stable.reset()
            previous = rows
        logger.warning('[岛屿-珍珠] 好友排行未加载出稳定的拜访按钮')
        return False

    def rank_visit_buttons(self):
        image = self.image_crop(self.RANK_SEARCH_AREA, copy=False)
        buttons = TEMPLATE_ISLAND_PEARL_RANK_VISIT.match_multi(
            image, similarity=0.85, threshold=5, name='pearl_rank_visit',
        )
        return sorted(buttons, key=lambda button: button.area[1])

    def find_rank_visit_candidates(self, skip_first=False):
        if not skip_first:
            self.device.screenshot()
        sx, sy, _, _ = self.RANK_SEARCH_AREA
        dx1, dy1, dx2, dy2 = self.RANK_PRICE_OFFSET
        candidates = []
        for local in self.rank_visit_buttons():
            x1, y1, x2, y2 = local.area
            x1, y1, x2, y2 = x1 + sx, y1 + sy, x2 + sx, y2 + sy
            visit_area = (x1, y1, x2, y2)
            visit = Button(area=visit_area, color=(), button=visit_area, name='PEARL_RANK_VISIT')
            left, right = sorted((x1 + dx1, x2 + dx2))
            top, bottom = sorted((y1 + dy1, y2 + dy2))
            price = self.read_number((left, top, right, bottom), 'pearl_rank_price')
            if price is not None and self.PRICE_MIN <= price <= self.PRICE_MAX:
                candidates.append({'visit_button': visit, 'price': price})
        return candidates

    def ocr_pearl_price(self, action):
        factor = 11 if action == 'buy' else 10
        for _ in range(3):
            self.device.screenshot()
            price = self.read_number(OCR_ISLAND_PEARL_PRICE, 'pearl_price')
            if price is not None and self.PRICE_MIN * factor <= price * 10 <= self.PRICE_MAX * factor:
                return price
        logger.warning('[岛屿-珍珠] 珍珠价格 OCR 失败')
        return None

    def ocr_weekly_purchase_count(self):
        ocr = Ocr(
            OCR_ISLAND_PEARL_WEEKLY_PURCHASE, lang='cnocr', letter=(156, 163, 177), threshold=128,
            alphabet='0123456789/IDSB', name='pearl_weekly_purchase',
        )
        for _ in range(3):
            self.device.screenshot()
            count = self.parse_weekly_purchase_count(ocr.ocr(self.device.image))
            if count is not None:
                return count
        logger.warning('[岛屿-珍珠] 本周采购额度 OCR 失败')
        return None

    @classmethod
    def parse_weekly_purchase_count(cls, text):
        value = text.translate(str.maketrans({'I': '1', 'D': '0', 'S': '5', 'B': '8', ' ': None}))
        quota = str(cls.WEEKLY_PURCHASE_QUOTA)
        if not value.endswith(quota):
            return None
        count = value[:-len(quota)].removesuffix('/')
        if count.isdecimal() and 0 <= int(count) <= cls.WEEKLY_PURCHASE_QUOTA:
            return int(count)
        return None

    def ocr_current_pearl_count(self):
        # The counter grows to the right. The asset only covers a short sample,
        # while the space before the next currency icon fits longer values.
        left, top, _, bottom = OCR_ISLAND_PEARL_CURRENT_COUNT.area
        area = (left, top, left + self.CURRENT_COUNT_WIDTH, bottom)
        for _ in range(3):
            self.device.screenshot()
            count = self.read_number(area, OCR_ISLAND_PEARL_CURRENT_COUNT.name)
            if count is not None:
                return count
        logger.warning('[岛屿-珍珠] 持有珍珠数 OCR 失败')
        return None

    def read_number(self, area, name):
        reader = PearlDigit(area, lang='cnocr', alphabet='0123456789IDSBOo', name=name)
        try:
            count = reader.ocr(self.device.image)
        except (ValueError, TypeError):
            return None
        return count if reader.last_valid else None

    def sell_all_current_pearls(self, count):
        for _ in range(5):
            if count is None:
                return False
            if count == 0:
                return True
            if not self.trade_pearl('sell', count):
                return False
            remaining = self.ocr_current_pearl_count()
            if remaining is None or remaining >= count:
                logger.warning('[岛屿-珍珠] 无法确认售卖后的库存下降，稍后重试')
                return False
            count = remaining
        return count == 0

    def trade_pearl(self, action, count):
        """交易前验证数量，点击确认后验证已返回正确的商店页。"""
        if action == 'buy':
            confirm, shop = ISLAND_PEARL_TRADE_BUY_CONFIRM, ISLAND_PEARL_SHOP_BUY_CHECK
        else:
            confirm, shop = ISLAND_PEARL_TRADE_SELL_CONFIRM, ISLAND_PEARL_SHOP_SELL_CHECK
        logger.attr('珍珠采购数量' if action == 'buy' else '珍珠售卖数量', count)

        for _ in self.loop(timeout=12, skip_first=False):
            if self.appear(confirm, offset=(20, 20)):
                break
            if self.appear_then_click(ISLAND_PEARL_TRADE, offset=(20, 20), interval=2):
                continue
            if self.ui_additional(get_ship=False):
                continue
        else:
            logger.warning('[岛屿-珍珠] 交易弹窗未打开')
            return False

        if not self.adjust_trade_count(count, confirm):
            return False
        self.device.click(confirm)
        settled = Timer(0.6, count=2)
        for _ in self.loop(timeout=15, skip_first=False):
            if self.handle_island_additional() or self.ui_additional(get_ship=False):
                settled.clear()
                continue
            if self.appear(shop, offset=(20, 20)) and not self.appear(confirm, offset=(20, 20)):
                if settled.start().reached():
                    return True
            else:
                settled.clear()
        logger.warning('[岛屿-珍珠] 交易结果未得到确认，稍后再次读取库存或配额')
        return False

    def adjust_trade_count(self, target, confirm):
        previous = None
        unchanged = 0
        for _ in self.loop(timeout=30, skip_first=False):
            if not self.appear(confirm, offset=(20, 20)):
                if self.ui_additional(get_ship=False):
                    continue
                continue
            current = self.read_number(OCR_ISLAND_PEARL_TRADE_COUNT, 'pearl_trade_count')
            if current is None:
                previous = None
                continue
            difference = target - current
            if difference == 0:
                if previous == target:
                    return True
                previous = target
                continue
            unchanged = unchanged + 1 if current == previous else 0
            if unchanged >= 4:
                break
            previous = current
            if abs(difference) >= 10:
                button = ISLAND_SHOP_BUY_AMOUNT_PLUS_TEN if difference > 0 else ISLAND_SHOP_BUY_AMOUNT_MINUS_TEN
                clicks = abs(difference) // 10
            else:
                button = ISLAND_SHOP_BUY_AMOUNT_PLUS_ONE if difference > 0 else ISLAND_SHOP_BUY_AMOUNT_MINUS_ONE
                clicks = abs(difference)
            self.device.multi_click(button, min(clicks, 20))
        logger.warning(f'[岛屿-珍珠] 未能把交易数量调整到 {target}')
        return False

    @classmethod
    def next_weekly_trade(cls, now):
        offset = server_time_offset()
        server_now = now - offset
        days = (cls.WEEKLY_TRADE_WEEKDAY - server_now.weekday()) % 7
        target = server_now.replace(hour=cls.WEEKLY_TRADE_HOUR, minute=0, second=0, microsecond=0)
        target += offset + timedelta(days=days)
        return target if target > now else target + timedelta(days=7)

    @staticmethod
    def next_daily_time(now, hour):
        offset = server_time_offset()
        target = (now - offset).replace(hour=hour, minute=0, second=0, microsecond=0) + offset
        return target if target > now else target + timedelta(days=1)
