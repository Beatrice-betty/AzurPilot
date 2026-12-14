"""大世界海域目标（海域探索）页签识别与进出界面回归测试。"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

import module.config.server as server
from module.base.utils import load_image
from module.os.operation_siren import OperationSiren
from module.os_handler.assets import (
    TARGET_ALL_OFF,
    TARGET_ALL_ON,
    TARGET_ENTER,
    TARGET_UNFINISHED_OFF,
    TARGET_UNFINISHED_ON,
)


def _make_os_instance():
    inst = object.__new__(OperationSiren)
    inst.config = SimpleNamespace(SERVER='cn')
    inst.device = SimpleNamespace(image=None, stuck_record_add=lambda *a, **kw: None)
    inst.interval_timer = {}
    return inst


def _build_synthetic_tab_frame(active_tab='all', text_dy=0):
    """构造 1280x720 的海域探索顶栏合成画面，模拟文字垂直偏移 text_dy 像素。"""
    img = np.full((720, 1280, 3), (12, 32, 48), dtype=np.uint8)
    light_bg = np.array([218, 223, 230], dtype=np.uint8)
    dark_bg = np.array([28, 44, 59], dtype=np.uint8)

    # 填充「全部」与「未完成」完整外框 (y=12..42)
    if active_tab == 'all':
        img[12:42, 935:1047] = light_bg
        img[12:42, 1047:1160] = dark_bg
        patch_all = load_image('./assets/cn/os_handler/TARGET_ALL_ON.png')[15:39, 940:1042]
        img[15 + text_dy:39 + text_dy, 940:1042] = patch_all
        patch_unf = load_image('./assets/cn/os_handler/TARGET_UNFINISHED_OFF.png')[15:39, 1052:1155]
        img[15 + text_dy:39 + text_dy, 1052:1155] = patch_unf
    else:
        img[12:42, 935:1047] = dark_bg
        img[12:42, 1047:1160] = light_bg
        patch_all = load_image('./assets/cn/os_handler/TARGET_ALL_OFF.png')[15:39, 940:1042]
        img[15 + text_dy:39 + text_dy, 940:1042] = patch_all
        patch_unf = load_image('./assets/cn/os_handler/TARGET_UNFINISHED_ON.png')[15:39, 1052:1155]
        img[15 + text_dy:39 + text_dy, 1052:1155] = patch_unf

    return img


def test_target_tab_templates_tolerate_vertical_font_shift():
    """TARGET_ALL_ON 与 TARGET_UNFINISHED_ON 避开外框边界后，文字上下偏移 1px 仍可稳定识别。"""
    old_server = server.server
    server.server = 'cn'
    try:
        inst = _make_os_instance()

        for dy in (-1, 0, 1):
            inst.device.image = _build_synthetic_tab_frame(active_tab='all', text_dy=dy)
            assert inst.appear(TARGET_ALL_ON, offset=(200, 20)), f'TARGET_ALL_ON 未在 dy={dy} 匹配'
            assert inst.appear(TARGET_ALL_ON, offset=0), f'TARGET_ALL_ON 颜色判定在 dy={dy} 失败'
            assert not inst.appear(TARGET_UNFINISHED_ON, offset=(200, 20))
            assert inst._is_in_os_target()

            inst.device.image = _build_synthetic_tab_frame(active_tab='unfinished', text_dy=dy)
            assert inst.appear(TARGET_UNFINISHED_ON, offset=(200, 20)), f'TARGET_UNFINISHED_ON 未在 dy={dy} 匹配'
            assert inst.appear(TARGET_UNFINISHED_ON, offset=0), f'TARGET_UNFINISHED_ON 颜色判定在 dy={dy} 失败'
            assert not inst.appear(TARGET_ALL_ON, offset=(200, 20))
            assert inst._is_in_os_target()
    finally:
        server.server = old_server


def test_os_target_enter_and_exit_use_tab_agnostic_check():
    """进入和退出海域目标界面应同时兼容「全部」与「未完成」页签。"""
    inst = _make_os_instance()
    inst.os_map_goto_globe = MagicMock()
    inst.os_globe_goto_map = MagicMock()
    inst.ui_click = MagicMock()
    inst.ui_back = MagicMock()

    inst._os_target_enter()
    inst.os_map_goto_globe.assert_called_once_with(unpin=False)
    inst.ui_click.assert_called_once_with(
        click_button=TARGET_ENTER,
        check_button=inst._is_in_os_target,
        offset=(200, 20),
        retry_wait=3,
        skip_first_screenshot=True,
    )

    inst._os_target_exit()
    inst.ui_back.assert_called_once_with(
        check_button=TARGET_ENTER,
        appear_button=inst._is_in_os_target,
        offset=(200, 20),
        retry_wait=3,
        skip_first_screenshot=True,
    )
    inst.os_globe_goto_map.assert_called_once_with()
