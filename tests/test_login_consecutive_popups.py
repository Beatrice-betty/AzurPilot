"""离线回归测试：登录与主界面连续弹窗处理及本地魔改共存边界。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import numpy as np

import module.config.server as server

server.server = 'cn'

from module.base.utils import load_image
from module.handler.assets import (
    AVATAR_EXPIRED,
    BUY_SKIN_GIVE_GIFT_CONFIRM,
    BUY_SKIN_GIVE_GIFT_UNCHECKED,
    GET_MISSION,
    LOGIN_ANNOUNCE_2,
    LOGIN_ANNOUNCE_UNCHECKED,
    LOGIN_RETURN_ENVELOPE,
    LOGIN_RETURN_INFO,
    LOGIN_RETURN_SIGN,
    LOGIN_RETURN_SIGN_UNCHECKED,
    POPUP_CONFIRM,
    REFLUX_GUIDE_1,
    REFLUX_GUIDE_2,
    REFLUX_GUIDE_3,
    REFLUX_LETTER,
)
from module.handler.info_handler import InfoHandler
from module.handler.login import LoginHandler
from module.ui.assets import SHOP_BACK_ARROW
from module.ui.page import page_main
from module.ui.ui import UI
from module.ui_white.assets import MAIL_FULL, POPUP_SINGLE_WHITE, RERUN_SELECT_CHECK


def make_blank_image():
    return np.zeros((720, 1280, 3), dtype=np.uint8)


def paste_button(canvas, button, dx=0, dy=0):
    """将指定 Button 的源图像贴到 1280x720 画布的 area(+dx, +dy) 处。"""
    src = load_image(button.file)
    x1, y1, x2, y2 = button.area
    canvas[y1 + dy:y2 + dy, x1 + dx:x2 + dx] = src[y1:y2, x1:x2]
    return canvas


def make_ui(image=None, cls=UI):
    ui = object.__new__(cls)
    ui.config = SimpleNamespace(SERVER='cn', BUTTON_OFFSET=(30, 30), data={})
    ui.device = Mock(image=make_blank_image() if image is None else image.copy())
    ui.interval_timer = {}
    return ui


class ConsecutivePopupsTests(unittest.TestCase):
    def test_login_does_not_exit_early_when_main_visible_under_popup(self):
        """主界面底图可见但仍有主界面弹窗时，登录循环必须重置确认计时并继续处理。"""
        login = make_ui(cls=LoginHandler)
        main_img = load_image(page_main.check_button.file)
        login.handle_bilibili_login_record = Mock(return_value=False)
        login.handle_emulator_ad = Mock(return_value=False)
        login.handle_cn_user_agreement = Mock(return_value=False)
        login.handle_popup_confirm = Mock(return_value=False)
        login.handle_urgent_commission = Mock(return_value=False)
        # 前 3 帧模拟主界面上叠加连续弹窗，之后稳定在主界面
        popup_results = [True, True, True] + [False] * 10
        login.ui_page_main_popups = Mock(side_effect=popup_results)
        login.device.mark_logged_in = Mock()
        clock = [100.0]

        def screenshot():
            if login.device.screenshot.call_count > 20:
                self.fail('登录循环未正常退出')
            clock[0] += 1.0
            login.device.image = main_img.copy()

        login.device.screenshot.side_effect = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            self.assertTrue(login._handle_app_login())

        # 前 3 帧都重置了 confirm_timer(1.5, count=4)，之后至少还要经过 4 帧主界面确认
        self.assertGreaterEqual(login.device.screenshot.call_count, 7)
        login.device.mark_logged_in.assert_called()

    def test_login_announce_2_checks_no_remind_then_closes(self):
        img = make_blank_image()
        paste_button(img, LOGIN_ANNOUNCE_2)
        paste_button(img, LOGIN_ANNOUNCE_UNCHECKED)
        ui = make_ui(img)

        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(LOGIN_ANNOUNCE_UNCHECKED)

        # 下一帧复选框已勾选（未勾选图消失），应点击关闭按钮
        img_checked = make_blank_image()
        paste_button(img_checked, LOGIN_ANNOUNCE_2)
        ui.device.image = img_checked
        self.assertTrue(ui.ui_page_main_popups())
        self.assertEqual(
            ui.device.click.call_args_list,
            [call(LOGIN_ANNOUNCE_UNCHECKED), call(LOGIN_ANNOUNCE_2)],
        )

    def test_reflux_envelope_resets_info_interval_and_completes_guides(self):
        # 1. 信封点击并重置 LOGIN_RETURN_INFO 冷却
        img_env = make_blank_image()
        paste_button(img_env, LOGIN_RETURN_ENVELOPE)
        ui = make_ui(img_env)
        ui.interval_reset = Mock()
        self.assertTrue(ui.handle_reflux())
        ui.device.click.assert_called_once_with(LOGIN_RETURN_ENVELOPE)
        ui.interval_reset.assert_called_once_with(LOGIN_RETURN_INFO)

        # 2. 回归签到页（带 REFLUX_LETTER）已勾选关闭后等待并点完三步引导
        img_sign = make_blank_image()
        paste_button(img_sign, LOGIN_RETURN_SIGN)
        paste_button(img_sign, REFLUX_LETTER)
        ui2 = make_ui(img_sign)
        clock = [10.0]

        g1 = paste_button(make_blank_image(), REFLUX_GUIDE_1)
        g2 = paste_button(make_blank_image(), REFLUX_GUIDE_2)
        g3 = paste_button(make_blank_image(), REFLUX_GUIDE_3)
        blank = make_blank_image()
        frames = [g1, g2, g3, blank, blank, blank]

        def next_shot():
            clock[0] += 0.5
            idx = min(ui2.device.screenshot.call_count - 1, len(frames) - 1)
            ui2.device.image = frames[idx].copy()

        ui2.device.screenshot.side_effect = next_shot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            self.assertTrue(ui2.handle_reflux())

        self.assertEqual(
            ui2.device.click.call_args_list,
            [
                call(LOGIN_RETURN_SIGN),
                call(REFLUX_GUIDE_1),
                call(REFLUX_GUIDE_2),
                call(REFLUX_GUIDE_3),
            ],
        )

    def test_avatar_and_skin_expired_use_separate_timers_and_block_fallback(self):
        # 头像框过期紧接皮肤过期（偏移 -13, -4）不得互相阻塞
        img_avatar = paste_button(make_blank_image(), AVATAR_EXPIRED)
        img_skin = paste_button(make_blank_image(), AVATAR_EXPIRED, dx=-13, dy=-4)
        ui = make_ui(img_avatar)
        ui.handle_popup_single = Mock(return_value=True)

        self.assertTrue(ui.ui_page_main_popups())
        # 冷却期内头像框过期直接返回 False，不落入 ITEM_EXPIRED 兜底
        self.assertFalse(ui.ui_page_main_popups())
        ui.handle_popup_single.assert_not_called()

        # 紧接着出现皮肤过期弹窗，独立计时器立即放行点击
        ui.device.image = img_skin
        self.assertTrue(ui.ui_page_main_popups())
        self.assertEqual(ui.device.click.call_count, 2)

    def test_build_ship_remind_not_stolen_by_urgent_commission(self):
        # 建造完成提醒确认按钮位于 GET_MISSION y 偏移 +28 处
        img = paste_button(make_blank_image(), GET_MISSION, dx=0, dy=28)
        handler = make_ui(img, cls=InfoHandler)
        handler._hot_fix_check_wait = Mock(
            reached=Mock(return_value=False),
            started=Mock(return_value=False),
        )
        self.assertFalse(handler.handle_urgent_commission())
        handler.device.click.assert_not_called()

        # 主界面弹窗中的 BuildShipRemindLayer 分支可正常点击 POPUP_CONFIRM(-155, 2, -144, 35)
        img_remind = paste_button(make_blank_image(), POPUP_CONFIRM, dx=-150, dy=15)
        ui = make_ui(img_remind)
        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(POPUP_CONFIRM)

    def test_mail_full_closes_via_x_and_cooldown_does_not_fall_back_to_single_white(self):
        img = make_blank_image()
        paste_button(img, MAIL_FULL)
        paste_button(img, POPUP_SINGLE_WHITE)
        ui = make_ui(img)

        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(MAIL_FULL)
        # 冷却期内不得落入 POPUP_SINGLE_WHITE（避免点确定打开邮箱）
        self.assertFalse(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(MAIL_FULL)

        # 非邮箱已满的普通白色单按钮弹窗仍保留兜底
        img_other = paste_button(make_blank_image(), POPUP_SINGLE_WHITE)
        ui.device.image = img_other
        self.assertTrue(ui.ui_page_main_popups())
        self.assertEqual(
            ui.device.click.call_args_list,
            [call(MAIL_FULL), call(POPUP_SINGLE_WHITE)],
        )

    def test_rerun_select_handles_ordinary_page_without_capsule_marker(self):
        img = paste_button(make_blank_image(), RERUN_SELECT_CHECK)
        ui = make_ui(img)
        ui.ui_page_os_popups = Mock(return_value=False)
        ui.handle_popup_confirm = Mock(return_value=False)
        ui.handle_urgent_commission = Mock(return_value=False)
        self.assertTrue(ui.ui_additional())
        ui.device.click.assert_called_once_with(SHOP_BACK_ARROW)

    def test_buy_skin_give_gift_fallback_works_when_cn_showcase_not_matched(self):
        img = make_blank_image()
        paste_button(img, BUY_SKIN_GIVE_GIFT_CONFIRM)
        paste_button(img, BUY_SKIN_GIVE_GIFT_UNCHECKED)
        ui = make_ui(img)
        ui.match_template_color = Mock(return_value=False)

        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(BUY_SKIN_GIVE_GIFT_UNCHECKED)

        img_checked = paste_button(make_blank_image(), BUY_SKIN_GIVE_GIFT_CONFIRM)
        ui.device.image = img_checked
        self.assertTrue(ui.ui_page_main_popups())
        self.assertEqual(
            ui.device.click.call_args_list,
            [call(BUY_SKIN_GIVE_GIFT_UNCHECKED), call(BUY_SKIN_GIVE_GIFT_CONFIRM)],
        )


if __name__ == '__main__':
    unittest.main()
