"""离线验证换装推荐弹窗的「不再提醒」勾选、降级点确定及登录流程。"""

import unittest
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np

import module.config.server as server

# 在加载游戏资源前固定国服，避免测试环境加载其他服务器的模板。
server.server = 'cn'

from module.base.utils import load_image
from module.handler.assets import (
    LOGIN_CHECK,
    SKIN_SHOWCASE_CONFIRM,
    SKIN_SHOWCASE_NO_REMIND,
)
from module.handler.login import LoginHandler
from module.ui.page import page_main, page_main_white
from module.ui.ui import UI


FIXTURES = Path(__file__).parent / 'fixtures'
POPUP_IMAGE = FIXTURES / 'skin_showcase_popup' / 'popup.png'


def make_ui(image=None, cls=UI):
    """只使用内存设备和最小配置，不初始化用户实例或连接模拟器。"""
    ui = object.__new__(cls)
    ui.config = SimpleNamespace(SERVER='cn', BUTTON_OFFSET=(30, 30), data={})
    ui.device = Mock(
        image=load_image(str(POPUP_IMAGE)) if image is None else image.copy()
    )
    ui.interval_timer = {}
    return ui


def with_checked_box(image):
    """在「不再提醒」黑框内绘制勾选标记，模拟点击黑框后的画面。"""
    checked = image.copy()
    cv2.polylines(
        checked,
        [np.array([[807, 648], [814, 655], [826, 640]])],
        isClosed=False,
        color=(240, 240, 240),
        thickness=2,
    )
    return checked


class SkinShowcasePopupTests(unittest.TestCase):
    def test_popup_recognizes_confirm_and_unchecked_box(self):
        ui = make_ui()
        self.assertTrue(ui.match_template_color(SKIN_SHOWCASE_CONFIRM, offset=(10, 10)))
        self.assertTrue(ui.match_template_color(SKIN_SHOWCASE_NO_REMIND, offset=(5, 5)))
        self.assertFalse(ui.is_in_main())

    def test_clicks_no_remind_checkbox_then_confirm_on_next_frame(self):
        ui = make_ui()
        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(SKIN_SHOWCASE_NO_REMIND)
        left, top, right, bottom = SKIN_SHOWCASE_NO_REMIND.button
        self.assertTrue(801 <= left < right <= 832)
        self.assertTrue(632 <= top < bottom <= 663)
        ui.device.screenshot.assert_not_called()

        # 下一帧黑框已出现勾选标记，直接点击「确定」关闭弹窗。
        ui.device.image = with_checked_box(ui.device.image)
        self.assertFalse(ui.match_template_color(SKIN_SHOWCASE_NO_REMIND, offset=(5, 5)))
        self.assertTrue(ui.ui_page_main_popups())
        self.assertEqual(
            ui.device.click.call_args_list,
            [call(SKIN_SHOWCASE_NO_REMIND), call(SKIN_SHOWCASE_CONFIRM)],
        )
        self.assertEqual(SKIN_SHOWCASE_CONFIRM.area, (1065, 632, 1124, 664))
        self.assertEqual(SKIN_SHOWCASE_CONFIRM.button, (1065, 632, 1124, 664))

        # 冷却期内不再重复点击「确定」。
        self.assertFalse(ui.ui_page_main_popups())
        self.assertEqual(ui.device.click.call_count, 2)

    def test_clicks_confirm_directly_when_checkbox_not_recognized(self):
        image = load_image(str(POPUP_IMAGE))
        # 遮挡黑框区域，模拟未识别到黑框的场景。
        image[628:668, 795:838] = 0
        ui = make_ui(image=image)
        self.assertFalse(ui.match_template_color(SKIN_SHOWCASE_NO_REMIND, offset=(5, 5)))
        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(SKIN_SHOWCASE_CONFIRM)

    def test_checkbox_cooldown_falls_back_to_confirm_without_looping(self):
        ui = make_ui()
        self.assertTrue(ui.ui_page_main_popups())
        # 即使下一帧黑框仍未变化（例如点击延迟或勾选样式接近），冷却期也会推进到点击确定。
        self.assertTrue(ui.ui_page_main_popups())
        self.assertEqual(
            ui.device.click.call_args_list,
            [call(SKIN_SHOWCASE_NO_REMIND), call(SKIN_SHOWCASE_CONFIRM)],
        )

    def test_checkbox_alone_without_confirm_does_not_click(self):
        image = load_image(str(POPUP_IMAGE))
        image[618:678, 970:1220] = 0
        ui = make_ui(image=image)
        self.assertTrue(ui.match_template_color(SKIN_SHOWCASE_NO_REMIND, offset=(5, 5)))
        self.assertFalse(ui.ui_page_main_popups())
        ui.device.click.assert_not_called()

    def test_detection_does_not_depend_on_skin_cards_or_gift_ribbon(self):
        image = load_image(str(POPUP_IMAGE))
        image[:615, :] = 0
        image[615:, :785] = 0
        # 按钮边框与左右装饰被遮挡时，仅凭「确定」二字区域仍可识别。
        image[618:678, 970:1062] = 0
        image[618:678, 1127:1220] = 0
        ui = make_ui(image=image)
        self.assertTrue(ui.ui_page_main_popups())
        ui.device.click.assert_called_once_with(SKIN_SHOWCASE_NO_REMIND)

    def test_other_pages_are_not_dismissed(self):
        images = [
            Path(page_main.check_button.file),
            Path(page_main_white.check_button.file),
            Path(LOGIN_CHECK.file),
            FIXTURES / 'capsule_rerun' / 'select.png',
        ]
        for path in images:
            with self.subTest(image=path):
                ui = make_ui(load_image(str(path)))
                self.assertFalse(ui.handle_skin_showcase_popup())
                ui.device.click.assert_not_called()

    def test_navigation_popup_chain_handles_popup(self):
        ui = make_ui()
        ui.ui_page_os_popups = Mock(return_value=False)
        ui.handle_popup_confirm = Mock(return_value=False)
        ui.handle_urgent_commission = Mock(return_value=False)
        self.assertTrue(ui.ui_additional())
        ui.device.click.assert_called_once_with(SKIN_SHOWCASE_NO_REMIND)


class SkinShowcaseLoginTests(unittest.TestCase):
    def test_login_dismisses_popup_and_confirms_main_page(self):
        popup_unchecked = load_image(str(POPUP_IMAGE))
        popup_checked = with_checked_box(popup_unchecked)
        popup_no_box = popup_unchecked.copy()
        popup_no_box[628:668, 795:838] = 0

        for main_page, has_checkbox in product((page_main, page_main_white), (True, False)):
            with self.subTest(theme=main_page.name, has_checkbox=has_checkbox):
                login = make_ui(cls=LoginHandler)
                login_image = load_image(LOGIN_CHECK.file)
                main_image = load_image(main_page.check_button.file)
                login.handle_cn_user_agreement = Mock(return_value=False)
                login.handle_popup_confirm = Mock(return_value=False)
                login.handle_urgent_commission = Mock(return_value=False)
                clock = [100.0]

                def screenshot():
                    count = login.device.screenshot.call_count
                    if count > 20:
                        self.fail('登录循环没有在主界面确认后退出')
                    clock[0] += 1
                    if count == 1:
                        login.device.image = login_image.copy()
                    elif count == 2:
                        login.device.image = (
                            popup_unchecked.copy() if has_checkbox else popup_no_box.copy()
                        )
                    elif has_checkbox and count == 3:
                        login.device.image = popup_checked.copy()
                    else:
                        login.device.image = main_image.copy()

                login.device.screenshot.side_effect = screenshot
                with patch('module.base.timer.time', side_effect=lambda: clock[0]):
                    self.assertTrue(login._handle_app_login())

                self.assertTrue(login.is_in_main())
                expected = [call(LOGIN_CHECK)]
                if has_checkbox:
                    expected.append(call(SKIN_SHOWCASE_NO_REMIND))
                expected.append(call(SKIN_SHOWCASE_CONFIRM))
                self.assertEqual(login.device.click.call_args_list, expected)
                login.device.app_stop.assert_not_called()
                login.device.app_start.assert_not_called()


if __name__ == '__main__':
    unittest.main()
