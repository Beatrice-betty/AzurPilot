from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import numpy as np
import pytest

from module.base.button import Button
from module.base.utils import load_image
from module.island import pearl_sell
from module.island.pearl_sell import IslandPearlSell
from module.island_pearl_sell.assets import TEMPLATE_ISLAND_PEARL_RANK_VISIT

RANK_FIXTURE = Path(__file__).parents[1] / 'fixtures' / 'pearl_rank' / 'friend_rank_visit.png'
STOCK_FIXTURES = Path(__file__).parents[1] / 'fixtures' / 'pearl_stock'


@pytest.fixture
def pearl():
    task = object.__new__(IslandPearlSell)
    task.config = SimpleNamespace(SERVER='cn', IslandPearlSell_BuyPrice=300, IslandPearlSell_SellPrice=900)
    task.goto_pearl_shop = Mock(return_value=True)
    task.leave_pearl_shop = Mock()
    task.visit_friend_by_rank = Mock(return_value=True)
    task.trade_pearl = Mock(return_value=True)
    return task


@pytest.mark.parametrize(('raw', 'quota'), [
    ('0/200', 0),
    ('I5B / 2DD', 158),
    ('40200', 40),
    ('200/200', 200),
    ('201/200', None),
    ('200', None),
    ('40/20', None),
    ('40/2/00', None),
    ('', None),
])
def test_parse_weekly_purchase_count(raw, quota):
    assert IslandPearlSell.parse_weekly_purchase_count(raw) == quota


@pytest.mark.parametrize(('quota', 'success', 'trades'), [
    (None, False, []),
    (0, True, []),
    (15, True, [call('buy', 15)]),
])
def test_rechecks_port_price_and_purchase_quota(pearl, quota, success, trades):
    pearl.ocr_pearl_price = Mock(side_effect=[350, 330])
    pearl.ocr_weekly_purchase_count = Mock(side_effect=[quota, 0])

    assert pearl.run_buy_phase() is success
    assert pearl.goto_pearl_shop.call_args_list == [call('sell'), call('buy')]
    pearl.visit_friend_by_rank.assert_called_once_with('buy', 300)
    assert pearl.trade_pearl.call_args_list == trades
    pearl.leave_pearl_shop.assert_called_once()


def test_port_price_must_still_be_at_or_below_limit(pearl):
    pearl.ocr_pearl_price = Mock(side_effect=[300, 331])
    pearl.ocr_weekly_purchase_count = Mock(return_value=20)

    assert not pearl.run_buy_phase()
    pearl.visit_friend_by_rank.assert_not_called()
    pearl.ocr_weekly_purchase_count.assert_not_called()
    pearl.trade_pearl.assert_not_called()


@pytest.mark.parametrize(('friend_price', 'success', 'trades'), [
    (None, False, []),
    (899, False, []),
    (900, True, [call('sell', 30)]),
])
def test_friend_sale_uses_current_friend_price_and_stock(pearl, friend_price, success, trades):
    pearl.ocr_current_pearl_count = Mock(side_effect=[50, 30, 0])
    pearl.ocr_pearl_price = Mock(side_effect=[750, friend_price])

    assert pearl.run_sell_phase() is success
    pearl.visit_friend_by_rank.assert_called_once_with('sell', 900)
    assert pearl.goto_pearl_shop.call_args_list == [call('sell'), call('sell', use_map=False)]
    assert pearl.trade_pearl.call_args_list == trades
    pearl.leave_pearl_shop.assert_called_once()


@pytest.mark.parametrize('remaining', [None, 50, 51])
def test_sale_stops_if_inventory_drop_cannot_be_confirmed(pearl, remaining):
    pearl.ocr_current_pearl_count = Mock(return_value=remaining)
    assert not pearl.sell_all_current_pearls(50)
    pearl.trade_pearl.assert_called_once_with('sell', 50)


def test_reads_existing_en_rank_screenshot(monkeypatch):
    from module.base.template import Template

    # Override this template alone so the EN replay does not change the process-wide server.
    template = Template(TEMPLATE_ISLAND_PEARL_RANK_VISIT.raw_file['en'])
    monkeypatch.setattr(pearl_sell, 'TEMPLATE_ISLAND_PEARL_RANK_VISIT', template)
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    image[200:540, 760:1200] = load_image(str(RANK_FIXTURE))
    task = object.__new__(IslandPearlSell)
    task.device = SimpleNamespace(image=image, screenshot=lambda: image)
    task.config = SimpleNamespace(SERVER='en')

    candidates = task.find_rank_visit_candidates()

    assert [row['visit_button'].area[1] for row in candidates] == [245, 364]
    assert [row['price'] for row in candidates] == [413, 884]


def test_rank_picks_best_price_and_includes_threshold():
    actual = object.__new__(IslandPearlSell)
    actual.loop = lambda **kwargs: iter([None])
    actual.appear_then_click = Mock(return_value=True)
    actual.wait_rank_rows = Mock(return_value=True)
    actual.device = SimpleNamespace(swipe_vector=Mock())
    actual.check_visit_friend_island = Mock(return_value=True)

    prices = [275, 300, 900, 995]
    buttons = [Button((0, 0, 10, 10), (), (0, 0, 10, 10), name=str(price)) for price in prices]
    actual.find_rank_visit_candidates = Mock(return_value=[
        {'visit_button': button, 'price': price} for button, price in zip(buttons, prices)
    ])

    assert actual.visit_friend_by_rank('buy', 275)
    actual.check_visit_friend_island.assert_called_once_with(buttons[0])
    assert actual.device.swipe_vector.call_count == actual.RANK_SWIPE_LIMIT
    actual.check_visit_friend_island.reset_mock()

    assert actual.visit_friend_by_rank('sell', 900)
    actual.check_visit_friend_island.assert_called_once_with(buttons[-1])


def test_weekly_trade_and_daily_refresh_use_server_timezone(monkeypatch):
    monkeypatch.setattr(pearl_sell, 'server_time_offset', lambda: timedelta(hours=7))

    assert IslandPearlSell.next_weekly_trade(datetime(2026, 12, 8, 7, 59)) == datetime(2026, 12, 8, 8)
    assert IslandPearlSell.next_weekly_trade(datetime(2026, 12, 8, 8)) == datetime(2026, 12, 15, 8)
    assert IslandPearlSell.next_daily_time(datetime(2026, 12, 8, 9, 59), 3) == datetime(2026, 12, 8, 10)
    assert IslandPearlSell.next_daily_time(datetime(2026, 12, 8, 10), 3) == datetime(2026, 12, 9, 10)


def test_failed_buy_retries_next_day_even_after_successful_sale(pearl, monkeypatch):
    now = datetime(2026, 12, 8, 1)
    monkeypatch.setattr(pearl_sell, 'current_time', lambda: now)
    monkeypatch.setattr(pearl_sell, 'server_time_offset', lambda: timedelta())
    pearl.config.IslandPearlSell_NextPearlTradeTime = now
    pearl.config.IslandPearlSell_BuyNextRun = now
    pearl.config.IslandPearlSell_DailyPriceRefresh = True
    pearl.config.task_delay = Mock()
    pearl.ui_ensure = Mock()
    pearl.run_buy_phase = Mock(return_value=False)
    pearl.run_sell_phase = Mock(return_value=True)

    pearl.run()

    pearl.run_buy_phase.assert_called_once()
    pearl.run_sell_phase.assert_called_once()
    assert pearl.config.IslandPearlSell_BuyNextRun == datetime(2026, 12, 9, 1)
    assert pearl.config.IslandPearlSell_NextPearlTradeTime == datetime(2026, 12, 9, 1)
    pearl.config.task_delay.assert_called_once_with(target=datetime(2026, 12, 8, 3))


@pytest.mark.parametrize('remaining', [None, 3, 15])
def test_purchase_retries_if_post_purchase_quota_is_not_exhausted(pearl, remaining):
    pearl.ocr_pearl_price = Mock(side_effect=[300, 330])
    pearl.ocr_weekly_purchase_count = Mock(side_effect=[15, remaining])

    assert not pearl.run_buy_phase()
    pearl.trade_pearl.assert_called_once_with('buy', 15)


def test_trade_is_never_confirmed_without_exact_amount():
    task = object.__new__(IslandPearlSell)
    task.loop = lambda **kwargs: iter([None])
    task.appear = Mock(return_value=True)
    task.adjust_trade_count = Mock(return_value=False)
    task.device = SimpleNamespace(click=Mock())

    assert not task.trade_pearl('buy', 15)
    task.device.click.assert_not_called()


def test_trade_does_not_repeat_unconfirmed_button_click():
    task = object.__new__(IslandPearlSell)
    task.loop = lambda **kwargs: iter([None, None, None])
    confirm = pearl_sell.ISLAND_PEARL_TRADE_BUY_CONFIRM
    task.appear = Mock(side_effect=lambda button, **kwargs: button is confirm)
    task.adjust_trade_count = Mock(return_value=True)
    task.device = SimpleNamespace(click=Mock())
    task.handle_island_additional = Mock(return_value=False)
    task.ui_additional = Mock(return_value=False)

    assert not task.trade_pearl('buy', 15)
    task.device.click.assert_called_once_with(confirm)


def test_trade_amount_waits_for_two_valid_target_readings():
    task = object.__new__(IslandPearlSell)
    task.loop = lambda **kwargs: iter(range(6))
    task.appear = Mock(return_value=True)
    task.read_number = Mock(side_effect=[5, None, 15, None, 15, 15])
    task.device = SimpleNamespace(multi_click=Mock())

    assert task.adjust_trade_count(15, pearl_sell.ISLAND_PEARL_TRADE_BUY_CONFIRM)
    task.device.multi_click.assert_called_once_with(pearl_sell.ISLAND_SHOP_BUY_AMOUNT_PLUS_TEN, 1)
    assert task.read_number.call_count == 6


@pytest.mark.parametrize('server', ['jp', 'tw'])
def test_missing_localized_shop_resources_skip_without_touching_game(pearl, server):
    pearl.config.SERVER = server
    pearl.config.task_delay = Mock()
    pearl.ui_ensure = Mock()

    pearl.run()

    pearl.ui_ensure.assert_not_called()
    pearl.config.task_delay.assert_called_once_with(server_update=True)


def test_english_friend_shop_uses_english_prompts():
    task = object.__new__(IslandPearlSell)
    task.config = SimpleNamespace(SERVER='en')
    task._visiting_friend = True
    task.island_map_goto = Mock(return_value=True)
    task.island_walk_route = Mock(return_value=True)
    task.loop = lambda **kwargs: iter([None, None])
    task.appear = Mock(side_effect=[False, True])
    task.appear_then_click = Mock(side_effect=[False, True])

    assert task.goto_pearl_shop('buy')

    task.island_map_goto.assert_called_once_with('port')
    task.island_walk_route.assert_called_once_with('PearlPort')
    assert task.appear_then_click.call_args_list == [
        call(pearl_sell.ISLAND_PEARL_SHOP_BUY_ENTER, offset=(40, 65), interval=2),
        call(pearl_sell.ISLAND_PEARL_SHOP_SELL_ENTER, offset=(40, 65), interval=2),
    ]


def test_reads_initial_trade_count_zero_from_original_cn_asset():
    button = pearl_sell.OCR_ISLAND_PEARL_TRADE_COUNT
    task = object.__new__(IslandPearlSell)
    task.device = SimpleNamespace(image=load_image(button.file))

    assert task.read_number(button, 'pearl_trade_count') == 0


@pytest.mark.parametrize('count', [180, 200])
def test_reads_trailing_zero_in_left_aligned_stock_count(count):
    # Game glyphs in the stock header, with the last glyph crossing the original crop edge.
    stock = load_image(str(STOCK_FIXTURES / f'stock_{count}.png'))
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    image[20:44, 960:1088] = stock
    task = object.__new__(IslandPearlSell)
    task.device = SimpleNamespace(image=image, screenshot=lambda: image)

    assert task.ocr_current_pearl_count() == count
