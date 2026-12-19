from difflib import SequenceMatcher
import os
import re

import numpy as np

from module.config.config import TaskEnd
from module.event.base import EventBase
from module.handler.assets import INFO_BAR_DETECT
from module.logger import logger
from module.ocr.ocr import Ocr

SP_DAILY_LIMIT_REACHED = 'EventSp daily challenge limit reached'

_SP_OCR_LANG = {
    'cn': 'cnocr',
    'en': 'cnocr',
    'jp': 'jp',
    'tw': 'tw',
}

_SP_TRIES_LABEL_KEYWORDS = {
    'cn': ('今日', '次数'),
    'tw': ('今日', '次數', '次数'),
    'jp': ('残り', '回数'),
    'en': ('attempts', 'remaining'),
}

# 20240725+ 活动 SP 选关页上「今日次数: 0/1」横幅相对 ENTRANCE.button 左上角的偏移。
# 旧版布局若偏移不同，parse_sp_daily_remain 会返回 None，不误判，由 enter_map 的 info_bar 兜底。
_SP_TRIES_OFFSET = {
    'cn': (145, -50, 320, -15),
    'tw': (145, -50, 320, -15),
    'jp': (145, -50, 320, -15),
    'en': (135, -50, 430, -15),
}


class _RawColorOcr(Ocr):
    """保留原始 RGB 色彩的 OCR，用于同时识别白色标签与绿/红剩余次数数字。"""

    def pre_process(self, image):
        return image


def is_event_sp_task(config, stage=None):
    """判断当前是否正在执行活动每日 SP 任务。

    每日挑战次数限制仅针对活动每日 SP（EventSp 的 sp 关卡），
    不扩展到主线、普通活动 ABCD 或其他战役任务。
    """
    task = getattr(config, 'task', None)
    if getattr(task, 'command', None) != 'EventSp':
        return False
    if stage is not None and str(stage).lower() != 'sp':
        return False
    return True


def get_sp_tries_area(entrance, image_shape, server='cn'):
    """根据已定位的 SP 入口按钮计算「今日次数」横幅的识别区域。"""
    button = getattr(entrance, 'button', None)
    if not button or len(button) != 4:
        return None
    if not image_shape or len(image_shape) < 2:
        return None
    height, width = int(image_shape[0]), int(image_shape[1])
    x0, y0 = int(button[0]), int(button[1])
    dx1, dy1, dx2, dy2 = _SP_TRIES_OFFSET.get(server, _SP_TRIES_OFFSET['cn'])
    x1 = max(0, min(width, x0 + dx1))
    y1 = max(0, min(height, y0 + dy1))
    x2 = max(0, min(width, x0 + dx2))
    y2 = max(0, min(height, y0 + dy2))
    if x2 - x1 < 40 or y2 - y1 < 15:
        return None
    return (x1, y1, x2, y2)


def parse_sp_daily_remain(text, server='cn'):
    """解析选关页 SP「今日次数」OCR 文本，返回剩余次数；不确定时返回 None。

    必须同时命中本服标签关键字与完整的 `当前/上限` 分数格式，
    避免把背景噪点或丢失斜杠的误读当成 0 次而跳过未打的 SP。
    """
    if not text:
        return None
    keywords = _SP_TRIES_LABEL_KEYWORDS.get(server, _SP_TRIES_LABEL_KEYWORDS['cn'])
    normalized = text.lower() if server == 'en' else text
    if not any(keyword in normalized for keyword in keywords):
        return None
    match = re.search(r'(\d+)\s*/\s*(\d+)', text)
    if not match:
        return None
    remain, total = int(match.group(1)), int(match.group(2))
    if total < 1 or remain < 0 or remain > total:
        return None
    return remain


def get_sp_daily_remain(image, entrance, server='cn'):
    """在 SP 选关页识别当日剩余挑战次数；无法确认时返回 None。"""
    if not isinstance(image, np.ndarray):
        return None
    area = get_sp_tries_area(entrance, image.shape, server=server)
    if area is None:
        return None
    lang = _SP_OCR_LANG.get(server, 'cnocr')
    ocr = _RawColorOcr(area, lang=lang, name='OCR_EVENT_SP_REMAIN')
    text = ocr.ocr(image)
    return parse_sp_daily_remain(text, server=server)


def match_sp_daily_limit_text(text, server='cn'):
    """判断 info_bar OCR 文本是否为游戏 `sp_no_quota`（SP 每日挑战次数已达上限）提示。"""
    if not text:
        return False
    if server == 'cn':
        cleaned = re.sub(r'\s+', '', text).lower()
        if '困难关卡' in cleaned:
            return False
        stripped = cleaned.lstrip('i1l个丨|!！')
        return (
            ('sp关卡' in cleaned and ('上限' in cleaned or '次数' in cleaned))
            or ('sp' in cleaned and '每日挑战次数已达上限' in cleaned)
            or ('sp' in cleaned and SequenceMatcher(None, stripped, 'sp关卡每日挑战次数已达上限').ratio() >= 0.72)
        )
    if server == 'tw':
        cleaned = re.sub(r'\s+', '', text).lower()
        if '困難關卡' in cleaned or '困难关卡' in cleaned:
            return False
        stripped = cleaned.lstrip('i1l个個丨|!！')
        return (
            (('sp關卡' in cleaned or 'sp关卡' in cleaned) and ('上限' in cleaned or '次數' in cleaned or '次数' in cleaned))
            or ('sp' in cleaned and ('每日挑戰次數已達上限' in cleaned or '每日挑战次数已达上限' in cleaned))
            or ('sp' in cleaned and SequenceMatcher(None, stripped, 'sp關卡每日挑戰次數已達上限').ratio() >= 0.72)
        )
    if server == 'en':
        cleaned = ''.join(ch for ch in text.lower() if ch.isalnum())
        stripped = cleaned.lstrip('il1')
        return (
            'cannotsortieanymoretoday' in cleaned
            or SequenceMatcher(None, stripped, 'youcannotsortieanymoretoday').ratio() >= 0.78
        )
    if server == 'jp':
        cleaned = re.sub(r'\s+', '', text)
        stripped = cleaned.lstrip('iIl1个丨|!！')
        return (
            'これ以上出撃できません' in cleaned
            or SequenceMatcher(None, stripped, '今日はこれ以上出撃できません').ratio() >= 0.75
        )
    return False


def is_sp_daily_limit_info_bar(image, server='cn'):
    """识别屏幕中部的 info_bar 是否显示 SP 每日挑战次数已达上限提示。"""
    if not isinstance(image, np.ndarray):
        return False
    lang = _SP_OCR_LANG.get(server, 'cnocr')
    ocr = Ocr(INFO_BAR_DETECT, lang=lang, letter=(255, 255, 255), threshold=128, name='OCR_SP_DAILY_LIMIT')
    text = ocr.ocr(image)
    return match_sp_daily_limit_text(text, server=server)


class CampaignSP(EventBase):
    def run(self, *args, **kwargs):
        event = self.get_capsule_event(self.config.Campaign_Event) or self
        folder = event.event_folder
        if not os.path.isfile(f'./campaign/{folder}/sp.py'):
            logger.info(f'No SP stage in {folder}, skip')
            self.config.Scheduler_Enable = False
            self.config.task_stop()

        try:
            event.run_stage(self.config.Campaign_Name, folder=folder, total=1)
        except TaskEnd:
            # Catch task switch
            pass
        if event.run_count > 0:
            self.config.task_delay(server_update=True)
        else:
            self.config.task_stop()
