"""设备交互的综合管理入口。整合截图、控制、输入和应用管理功能，
内置防卡死检测（GameStuckError）和点击频率控制（GameTooManyClickError）。"""

# 此文件定义了 Device 类，是脚本与设备交互的综合管理入口。
# 负责整合截图、点击、输入功能，并由于内置了防卡死检测和点击频率控制，能有效提高脚本自动化运行的稳定性。
import collections
import re
from contextlib import contextmanager

import cv2
from lxml import etree

from module.device.env import IS_WINDOWS, IS_MACINTOSH
# 在导入 adbutils 和 uiautomator2 之前修补 pkg_resources
from module.device.pkg_resources import get_distribution

# 防止被导入优化器移除
_ = get_distribution

from module.base.decorator import has_cached_property
from module.base.timer import Timer
from module.base.utils import limit_in
from module.config.time_source import now as current_time
from module.config.utils import get_server_next_update
from module.device.app_control import AppControl
from module.device.control import Control, wait_control_interval
from module.device.input import Input
from module.device.platform import Platform
from module.device.screenshot import Screenshot
from module.exception import (EmulatorNotRunningError, EmulatorOpBusy, GameLoggedInElsewhereError,
                              GameNotRunningError, GameStuckError, GameTooManyClickError, RequestHumanTakeover)
from module.handler.assets import GET_MISSION, LOGIN_SETTINGS_GEAR
from module.logger import logger


def show_function_call():
    """打印当前调用栈回溯信息，用于诊断卡死或点击异常来源。"""
    import os
    import traceback
    stack = traceback.extract_stack()
    func_list = []
    for row in stack:
        filename, line_number, function_name, _ = row
        filename = os.path.basename(filename)
        # 示例: /tasks/character/switch.py:64 character_update()
        func_list.append([filename, str(line_number), function_name])
    max_filename = max([len(row[0]) for row in func_list])
    max_linenum = max([len(row[1]) for row in func_list]) + 1

    def format_(file, line, func):
        file = file.rjust(max_filename, " ")
        line = f'L{line}'.rjust(max_linenum, " ")
        if not func.startswith('<'):
            func = f'{func}()'
        return f'{file} {line} {func}'

    func_list = [f'\n{format_(*row)}' for row in func_list]
    logger.info('函数调用:' + ''.join(func_list))


class Device(Screenshot, Control, AppControl, Input):
    """
    设备交互管理类，整合截图、控制、应用管理和输入功能。

    通过多重继承组合 Screenshot、Control、AppControl、Input 四个模块，
    并通过 Platform 委托模拟器管理操作。
    """
    _screen_size_checked = False
    detect_record = set()
    click_record = collections.deque(maxlen=50)
    stuck_timer = Timer(60, count=60).start()
    stuck_timer_long = Timer(195, count=195).start()
    stuck_long_wait_list = ['BATTLE_STATUS_S', 'PAUSE', 'LOGIN_CHECK', 'TEMPLATE_MANJUU']
    stuck_detection = True
    _prev_fingerprint = None
    _stuck_image_timer = Timer(30, count=0)

    def __init__(self, *args, auto_start_emulator=True, initialize_runtime=True, **kwargs):
        """
        初始化设备连接。

        Args:
            auto_start_emulator: 连接不到设备时是否自动启动模拟器。
            initialize_runtime: 是否执行常规运行时初始化，包括配置修正、
                基准测试和控制预热。仅供受限的收尾操作关闭。
        """
        # 初始化模拟器管理平台
        self._platform = None
        self.click_record = collections.deque(maxlen=50)

        for trial in range(4):
            try:
                super().__init__(*args, **kwargs)
                break
            except EmulatorNotRunningError:
                if not auto_start_emulator:
                    raise
                if trial >= 3:
                    logger.error('[Device] 3 次启动尝试后设备仍离线，交由调用方恢复')
                    # 有限启动尝试耗尽不代表配置错误，保留离线异常供上层决定。
                    raise
                # 尝试启动模拟器
                if self.emulator_instance is not None:
                    try:
                        # 传 trial 让等待时间随重试次数逐级放宽（60 → 90 → …），
                        # 与调度器侧的 _try_restart_emulator 同一套阶梯
                        self.emulator_start(failures=trial)
                    except EmulatorOpBusy as e:
                        # 已有其它恢复流程在操作模拟器（通常是正在冷启动它）。
                        # 这不是本设备启动失败，而是"暂时不可用"：直接冒泡成
                        # EmulatorNotRunningError 交给调度器的恢复路径，
                        # 否则会白跑 4 次尝试并把调度器以 RequestHumanTakeover 停掉。
                        logger.warning(f'[Device] {e}')
                        raise EmulatorNotRunningError(str(e)) from e
                else:
                    logger.critical(
                        f'错误 未找到序列号为 "{self.config.Emulator_Serial}" 的模拟器，'
                        f'请设置一个正确的序列号'
                    )
                    raise RequestHumanTakeover

        # 确保 package 属性存在（部分连接模式可能不会设置它）
        # AppControl.app_is_running() 会用到此属性
        if not hasattr(self, 'package'):
            # 回退到配置值；如果是 'auto'，后续检测会更新它
            self.package = getattr(self.config, 'Emulator_PackageName', 'auto')

        if initialize_runtime:
            # 自动填充模拟器信息
            if IS_WINDOWS and self.config.EmulatorInfo_Emulator == 'auto':
                _ = self.emulator_instance

            # Mac 上提升运行中模拟器的优先级
            if IS_MACINTOSH:
                try:
                    self.platform.boost_running_emulator_priority()
                except Exception as e:
                    logger.warning(f'[设备-模拟器] 提升模拟器优先级失败: {e}')

            self.screenshot_interval_set()
            self.method_check()

            # 自动选择最快的截图方式
            if not self.config.is_template_config and self.config.Emulator_ScreenshotMethod == 'auto':
                self.run_simple_screenshot_benchmark()
            # 自动选择 OCR 设备
            if not self.config.is_template_config and self.config.Optimization_OcrDevice == 'auto':
                self.run_simple_ocr_benchmark()

            # 提前初始化控制方式
            if self.config.is_actual_task:
                if self.config.Emulator_ControlMethod == 'MaaTouch':
                    self.early_maatouch_init()
                if self.config.Emulator_ControlMethod == 'minitouch':
                    self.early_minitouch_init()
        else:
            self._set_screenshot_interval_readonly()

    @classmethod
    def for_existing_device(cls, config):
        """连接已运行的设备，不启动模拟器或修改配置。

        用于调度器停止后的短暂收尾操作。连接失败会直接抛出
        ``EmulatorNotRunningError``，调用方应记录后结束，不得转为启动流程。
        """
        return cls(config=config, auto_start_emulator=False, initialize_runtime=False)

    def _set_screenshot_interval_readonly(self):
        """按现有配置设置截图间隔，但不修正或写回配置。"""
        interval = self.config.Optimization_ScreenshotInterval
        maximum = 0.2 if self.config.Emulator_ScreenshotMethod in ['nemu_ipc', 'ldopengl'] else 0.3
        interval = limit_in(interval, 0.001, maximum)
        if self.config.Emulator_ScreenshotMethod == 'scrcpy':
            interval = 0.1
        self._screenshot_interval.limit = interval

    @property
    def platform(self):
        """
        获取模拟器管理平台实例。

        惰性初始化，首次访问时创建 Platform 实例。
        """
        if self._platform is None:
            # 当模拟器离线时（通常是需要自动启动的场景），
            # 必须避免在此触发完整的 ADB 连接，否则 Platform 会再次抛出
            # EmulatorNotRunningError，而此时 Device.__init__ 正在处理该异常。
            #
            # 因此使用 connect=False 构造 Platform，仅执行轻量初始化
            # （config/adb_client/serial），足以发现 emulator_instance 和
            # 调用 emulator_start()；真正的 ADB 连接在 Device 初始化完成后
            # 由 Connection 完成。
            self._platform = Platform(self.config, connect=False)
        return self._platform

    @property
    def emulator_instance(self):
        """
        获取当前模拟器实例。

        Returns:
            模拟器实例对象，未找到时返回 None。
        """
        return self.platform.emulator_instance

    def emulator_start(self, deep=False, failures=0):
        """
        启动模拟器，委托给平台特定实现。

        Args:
            deep (bool): 深度重启标志（结束 MuMu 全部进程再启动）。
                仅 MuMu12 有对应实现，其它平台忽略该参数。
            failures (int): 本次之前已连续失败几次，平台据此选取启动监视的
                等待时长（越长越有耐心）；其它平台忽略。
        """
        return self.platform.emulator_start(deep=deep, failures=failures)

    def emulator_stop(self):
        """
        停止模拟器，委托给平台特定实现。
        """
        return self.platform.emulator_stop()

    def run_simple_screenshot_benchmark(self):
        """
        运行截图方式基准测试，每种方式测试 3 次，选择最快的写入配置。
        """
        logger.info('[设备-基准测试] 运行截图方式基准测试')
        # 先检查分辨率
        self.resolution_check_uiautomator2()
        # 执行基准测试
        from module.daemon.benchmark import Benchmark
        bench = Benchmark(config=self.config, device=self)
        method = bench.run_simple_screenshot_benchmark()
        # 写入配置（控制方式不做联动改写，尊重用户手动选择）
        with self.config.multi_set():
            self.config.Emulator_ScreenshotMethod = method

    def run_simple_ocr_benchmark(self):
        """
        运行 OCR 设备基准测试，优先测试 GPU。

        准确率 100% 则选择 'gpu'，否则回退到 'cpu'。
        """
        logger.info('[设备-基准测试] 运行OCR设备基准测试')
        from module.daemon.ocr_benchmark import OcrBenchmark
        bench = OcrBenchmark(config=self.config, device=self)
        device = bench.run_simple_ocr_benchmark()
        # 写入配置
        with self.config.multi_set():
            self.config.Optimization_OcrDevice = device
            # 写入配置后需要重新执行 reset_ocr_model()。
            # 因为 run_simple_ocr_benchmark() 内部会覆盖并调用 reset，
            # 必须确保最终状态与刚保存的配置一致。
            from module.ocr.al_ocr import reset_ocr_model
            reset_ocr_model()

    def method_check(self):
        """
        检查截图方式和控制方式的组合是否合法。
        """
        if self.serial == 'azurpilot_android':
            if self.config.Emulator_ScreenshotMethod != 'azurpilot_android' \
                    or self.config.Emulator_ControlMethod != 'azurpilot_android':
                raise RequestHumanTakeover('Android 虚拟屏必须同时选择 azurpilot_android 截图和控制方式')
            return
        # Hermit 仅允许在 VMOS 上使用
        if self.config.Emulator_ControlMethod == 'Hermit' and not self.is_vmos:
            logger.warning('[设备-方法] 控制方式Hermit仅允许在VMOS上使用')
            self.config.Emulator_ControlMethod = 'MaaTouch'
        if self.config.Emulator_ScreenshotMethod == 'ldopengl' \
                and self.config.Emulator_ControlMethod == 'minitouch':
            logger.warning('[设备-方法] 雷电模拟器请使用MaaTouch')
            self.config.Emulator_ControlMethod = 'MaaTouch'

        # nemu_ipc 和 ldopengl 在非对应模拟器上回退到 auto
        if self.config.Emulator_ScreenshotMethod == 'nemu_ipc':
            if not (self.is_emulator and self.is_mumu_family):
                logger.warning('[设备-方法] 截图方式nemu_ipc仅支持MuMu模拟器，回退到auto')
                self.config.Emulator_ScreenshotMethod = 'auto'
        if self.config.Emulator_ScreenshotMethod == 'ldopengl':
            if not (self.is_emulator and self.is_ldplayer_bluestacks_family):
                logger.warning('[设备-方法] 截图方式ldopengl仅支持雷电模拟器，回退到auto')
                self.config.Emulator_ScreenshotMethod = 'auto'
        # DroidCast 支持 SDK 23 (Android 6.0) 至 SDK 33 (Android 13)
        if self.config.Emulator_ScreenshotMethod in ['DroidCast', 'DroidCast_raw']:
            if self.sdk_ver < 23 or self.sdk_ver > 33:
                logger.warning(
                    f'[设备-方法] 截图方式{self.config.Emulator_ScreenshotMethod}仅支持Android 6至13，'
                    f'当前sdk_ver={self.sdk_ver}，回退到auto'
                )
                self.config.Emulator_ScreenshotMethod = 'auto'
        if not IS_WINDOWS and self.config.Emulator_ScreenshotMethod in ['nemu_ipc', 'ldopengl']:
            logger.warning(f'[设备-方法] 截图方式{self.config.Emulator_ScreenshotMethod}仅支持Windows，'
                           f'回退到auto')
            self.config.Emulator_ScreenshotMethod = 'auto'

        # nemu_ipc 控制不做强制配套，截图与控制通路相互独立，混搭（nemu_ipc 截图 +
        # MaaTouch/minitouch 控制）完全可用且为推荐形态。
        # 历史说明：上游 2024-04 曾加入强制配套（2a74c338a），三天后因「慢 PC 上
        # nemu_ipc 滑动丢步（bad swipes on slow PC，76da1ce13）」注释弃用。本仓库
        # 短暂恢复过强制联动，实测会静默覆盖用户手动选择的 MaaTouch，故再次取消。
        # nemu_ipc 控制保留为 ControlMethod 可选项（帮助文本含警告）：其触控走模拟器
        # 内部 RPC，低性能电脑上滑动易丢步、拖拽易变形，调用偶发挂死会丢失点击；
        # 是否使用由用户自行决定，出现滑动/拖拽异常时换回 minitouch/MaaTouch 即可。

    LOGGED_IN_ELSEWHERE_AREA = (400, 290, 880, 400)
    LOGGED_IN_ELSEWHERE_CJK_KEYWORDS = (
        '别处登录',
        '别处登陆',
        '別處登錄',
        '別處登入',
        '其他地方登錄',
        '其他地方登入',
        '他の端末',
        '別の端末',
        '別端末',
        '別の場所',
    )
    LOGGED_IN_ELSEWHERE_EN_KEYWORDS = (
        'logged in elsewhere',
        'logged in on another',
        'another device',
    )
    LOGGED_IN_ELSEWHERE_NON_KICK_CJK_KEYWORDS = (
        '服务器维护',
        '伺服器維護',
        'メンテナンス',
        '网络异常',
        '網路異常',
        '通信エラー',
        'ネットワーク',
        '离线时间过长',
        '離線時間過長',
        '连接已断开',
        '連接已斷開',
        '接続が切れ',
        '数据验证失败',
        '數據驗證失敗',
        '登录数据失效',
        '登錄數據失效',
        '登入資料失效',
    )
    LOGGED_IN_ELSEWHERE_NON_KICK_EN_KEYWORDS = (
        'maintenance',
        'network error',
        'connection lost',
        'disconnected from server',
        'offline for too long',
        'verification failed',
        'login data expired',
    )

    @classmethod
    def _is_logged_in_elsewhere_text(cls, text):
        """判断弹窗正文 OCR 文本是否表示账号在别处登录。"""
        if not text:
            return False
        compact = re.sub(r'\s+', '', str(text)).lower()
        if any(keyword in compact for keyword in cls.LOGGED_IN_ELSEWHERE_CJK_KEYWORDS):
            return True
        normalized_en = ' '.join(str(text).lower().split())
        return any(keyword in normalized_en for keyword in cls.LOGGED_IN_ELSEWHERE_EN_KEYWORDS)

    @classmethod
    def _is_non_elsewhere_disconnect_text(cls, text):
        """判断弹窗正文是否为维护、网络异常等非别处登录断线提示。"""
        if not text:
            return False
        compact = re.sub(r'\s+', '', str(text)).lower()
        if any(keyword in compact for keyword in cls.LOGGED_IN_ELSEWHERE_NON_KICK_CJK_KEYWORDS):
            return True
        normalized_en = ' '.join(str(text).lower().split())
        return any(keyword in normalized_en for keyword in cls.LOGGED_IN_ELSEWHERE_NON_KICK_EN_KEYWORDS)

    def mark_logged_in(self):
        """标记当前会话已确认进入游戏内界面，允许启用登录页兜底检测。"""
        self._logged_in_confirmed = True
        for name in (
            '_logged_in_elsewhere_login_screen_timer',
            '_logged_in_elsewhere_non_kick_timer',
        ):
            timer = self.__dict__.get(name)
            if timer is not None:
                timer.clear()

    def reset_logged_in_state(self):
        """重置登录态与别处登录检测缓存（应用启停或重新登录前调用）。"""
        self._logged_in_confirmed = False
        self._logged_in_elsewhere_checked_seq = None
        for name in (
            '_logged_in_elsewhere_ocr_timer',
            '_logged_in_elsewhere_empty_defer_timer',
            '_logged_in_elsewhere_login_screen_timer',
            '_logged_in_elsewhere_non_kick_timer',
        ):
            timer = self.__dict__.get(name)
            if timer is not None:
                timer.clear()

    @contextmanager
    def suppress_login_screen_elsewhere_check(self):
        """在主动登录/重启流程中抑制登录页齿轮兜底误判（弹窗 OCR 仍保持生效）。"""
        self._suppress_login_screen_check = self.__dict__.get('_suppress_login_screen_check', 0) + 1
        self._logged_in_confirmed = False
        login_timer = self.__dict__.get('_logged_in_elsewhere_login_screen_timer')
        if login_timer is not None:
            login_timer.clear()
        try:
            yield
        finally:
            self._suppress_login_screen_check = max(
                0, self.__dict__.get('_suppress_login_screen_check', 1) - 1
            )

    def is_login_screen_elsewhere_suppressed(self):
        """当前是否处于主动登录流程（允许停留在登录界面）。"""
        return self.__dict__.get('_suppress_login_screen_check', 0) > 0

    def has_non_elsewhere_disconnect(self):
        """近期是否已识别到维护或网络断线等非别处登录弹窗。"""
        timer = self.__dict__.get('_logged_in_elsewhere_non_kick_timer')
        return timer is not None and timer.started() and not timer.reached()

    def is_on_login_screen(self, image=None):
        """通过登录页右上角固定设置齿轮判断是否位于登录主界面（兼容半透明弹窗遮罩）。"""
        img = self.image if image is None else image
        if img is None or getattr(img, 'shape', (0, 0))[:2] != (720, 1280):
            return False
        return bool(LOGIN_SETTINGS_GEAR.match(img, offset=(20, 20)))

    def should_defer_get_mission_click(self):
        """判断当前帧是否应延后点击 GET_MISSION，避免把别处登录弹窗误点为紧急委托。

        当开启别处登录冷却、不在主动登录流程且非已知维护/网络断线时：
        1. 若背景已是登录界面（右上角设置齿轮），绝不是局内紧急委托，必须拒绝点击；
        2. 若弹窗刚淡入导致首帧 OCR 为空且仍在短暂等待窗内，先等下一帧弹窗稳定再判定。
        """
        if not getattr(self.config, 'EmulatorManagement_LoggedInElsewhereEnable', False):
            return False
        if self.is_login_screen_elsewhere_suppressed() or self.has_non_elsewhere_disconnect():
            return False
        if self.is_on_login_screen(self.image):
            return True
        empty_defer = self.__dict__.get('_logged_in_elsewhere_empty_defer_timer')
        return empty_defer is not None and empty_defer.started() and not empty_defer.reached()

    def _ocr_logged_in_elsewhere_text(self, image):
        """对单按钮信息弹窗正文区域执行白色文字 OCR。"""
        import module.config.server as server
        from module.ocr.ocr import Ocr

        lang_map = {
            'tw': 'tw',
            'jp': 'jp',
            'en': 'ppocr_v6',
        }
        lang = lang_map.get(server.server, 'cnocr')
        ocr = Ocr(
            self.LOGGED_IN_ELSEWHERE_AREA,
            lang=lang,
            letter=(255, 255, 255),
            threshold=128,
            name='LOGGED_IN_ELSEWHERE',
        )
        ocr.SHOW_LOG = False
        return ocr.ocr(image)

    def handle_logged_in_elsewhere(self, force=False):
        """检测「您在别处登录」弹窗及被踢回登录页状态；开启功能时抛出异常以关闭模拟器并等待重启。

        两层检测：
        1. 单按钮信息弹窗（GET_MISSION）出现时执行局部 OCR，命中别处登录关键字立即抛出；
           OCR 为空（如弹窗淡入动画帧）时不进入 1 秒节流，避免锁死后续帧识别。
        2. 已确认进入游戏内且非主动登录流程时，若画面稳定停留在登录界面（右上角设置齿轮
           LOGIN_SETTINGS_GEAR），且非维护/网络异常等已知断线，同样抛出异常进入冷却等待。

        Args:
            force (bool): 为 True 时跳过 1 秒 OCR 节流（用于点击 GET_MISSION 前的强制复核）。

        Returns:
            bool: 未命中或功能未开启时返回 False。

        Raises:
            GameLoggedInElsewhereError: 确认当前为别处登录弹窗或被踢回登录界面时抛出。
        """
        if not getattr(self.config, 'EmulatorManagement_LoggedInElsewhereEnable', False):
            return False
        if self.image is None or getattr(self.image, 'shape', (0, 0))[:2] != (720, 1280):
            return False

        timer = self.__dict__.get('_logged_in_elsewhere_ocr_timer')
        empty_defer = self.__dict__.get('_logged_in_elsewhere_empty_defer_timer')
        current_seq = self.__dict__.get('_screenshot_seq')

        if GET_MISSION.match(self.image, offset=(30, 30)):
            already_checked = (
                current_seq is not None
                and self.__dict__.get('_logged_in_elsewhere_checked_seq') == current_seq
            )
            throttled = (
                not force
                and timer is not None
                and timer.started()
                and not timer.reached()
            )
            if not already_checked and not throttled:
                try:
                    text = self._ocr_logged_in_elsewhere_text(self.image)
                except Exception as e:
                    logger.warning(f'[设备-别处登录] 弹窗文本 OCR 识别失败，已跳过本次检测: {e}')
                    if timer is None:
                        timer = Timer(1.0)
                        self._logged_in_elsewhere_ocr_timer = timer
                    timer.reset()
                    text = None

                if text is not None:
                    if self._is_logged_in_elsewhere_text(text):
                        if timer is not None:
                            timer.clear()
                        if empty_defer is not None:
                            empty_defer.clear()
                        self._logged_in_elsewhere_checked_seq = None
                        logger.warning(f'[设备-别处登录] 检测到别处登录弹窗: {text!r}')
                        raise GameLoggedInElsewhereError(text)

                    compact = re.sub(r'\s+', '', str(text))
                    if compact:
                        if empty_defer is not None:
                            empty_defer.clear()
                        if self._is_non_elsewhere_disconnect_text(text):
                            non_kick = self.__dict__.get('_logged_in_elsewhere_non_kick_timer')
                            if non_kick is None:
                                non_kick = Timer(15.0)
                                self._logged_in_elsewhere_non_kick_timer = non_kick
                            non_kick.reset()
                            login_timer = self.__dict__.get('_logged_in_elsewhere_login_screen_timer')
                            if login_timer is not None:
                                login_timer.clear()
                        if timer is None:
                            timer = Timer(1.0)
                            self._logged_in_elsewhere_ocr_timer = timer
                        timer.reset()
                        if current_seq is not None:
                            self._logged_in_elsewhere_checked_seq = current_seq
                    else:
                        # 弹窗淡入首帧可能读出空字符串：不节流，并短暂阻止 GET_MISSION 被误点为紧急委托。
                        if timer is not None:
                            timer.clear()
                        if empty_defer is None:
                            empty_defer = Timer(1.5)
                            self._logged_in_elsewhere_empty_defer_timer = empty_defer
                        if not empty_defer.started():
                            empty_defer.start()
        else:
            if timer is not None:
                timer.clear()
            if empty_defer is not None:
                empty_defer.clear()
            self._logged_in_elsewhere_checked_seq = None

        if (self.__dict__.get('_logged_in_confirmed', False)
                and not self.is_login_screen_elsewhere_suppressed()
                and not self.has_non_elsewhere_disconnect()):
            login_timer = self.__dict__.get('_logged_in_elsewhere_login_screen_timer')
            if self.is_on_login_screen(self.image):
                if login_timer is None:
                    login_timer = Timer(2.0, count=3)
                    self._logged_in_elsewhere_login_screen_timer = login_timer
                login_timer.start()
                if login_timer.reached():
                    login_timer.clear()
                    logger.warning('[设备-别处登录] 检测到账号已返回登录界面（右上角设置齿轮）')
                    raise GameLoggedInElsewhereError('账号已返回登录界面')
            elif login_timer is not None:
                login_timer.clear()
        else:
            login_timer = self.__dict__.get('_logged_in_elsewhere_login_screen_timer')
            if login_timer is not None:
                login_timer.clear()

        return False

    def handle_night_commission(self, daily_trigger='21:00', threshold=30):
        """
        检测并处理夜间委托刷新弹窗。

        Args:
            daily_trigger: 委托刷新时间点。
            threshold: 刷新时间前后多少秒内触发检测。

        Returns:
            是否点击了委托弹窗。
        """
        update = get_server_next_update(daily_trigger=daily_trigger)
        now = current_time()
        diff = (update.timestamp() - now.timestamp()) % 86400
        if threshold < diff < 86400 - threshold:
            return False

        if self.should_defer_get_mission_click():
            return False

        if GET_MISSION.match(self.image, offset=True):
            logger.info('[设备-委托] 夜间委托出现')
            self.click(GET_MISSION)
            return True

        return False

    def screenshot(self):
        """
        截取屏幕截图，包含卡死检测和夜间委托处理。

        Returns:
            截图图像，numpy 数组格式。
        """
        self.stuck_record_check()

        try:
            super().screenshot()
        except RequestHumanTakeover:
            if self.serial == 'azurpilot_android':
                raise
            if not self.ascreencap_available:
                logger.error('[设备-截图] 当前设备aScreenCap不可用，回退到auto')
                self.run_simple_screenshot_benchmark()
                super().screenshot()
            else:
                raise

        self._screenshot_seq = self.__dict__.get('_screenshot_seq', 0) + 1
        self.handle_logged_in_elsewhere()

        if self.handle_night_commission():
            super().screenshot()
            self._screenshot_seq = self.__dict__.get('_screenshot_seq', 0) + 1
            self.handle_logged_in_elsewhere()

        self._check_image_stuck()
        from module.statistics.resource_flow import reward_frame
        reward_frame(self.config, self.image)
        from module.runtime.worker_events import WorkerHeartbeatMode, heartbeat
        heartbeat(WorkerHeartbeatMode.ACTIVE, 'screenshot', min_interval=5.0)
        return self.image

    def dump_hierarchy(self) -> etree._Element:
        """导出当前界面 UI 控件树层次结构。

        Returns:
            界面控件树的根节点 Element 对象。
        """
        self.stuck_record_check()
        return super().dump_hierarchy()

    def release_resource(self):
        """释放当前设备会话占用的连接、监听与原生 IPC 句柄。"""
        super().release_resource()
        if has_cached_property(self, 'nemu_ipc'):
            self.nemu_ipc_release()

    def release_during_wait(self):
        """等待期间释放截图资源与历史截图缓存，避免后台持续占用内存。"""
        # Scrcpy 服务端持续发送视频流，等待期间需要停止
        if self.config.Emulator_ScreenshotMethod == 'scrcpy':
            self._scrcpy_server_stop()
        if self.config.Emulator_ScreenshotMethod == 'nemu_ipc':
            self.nemu_ipc_release()
        # 清空空闲前累积的未压缩截图原图缓存，唤醒后下一轮任务会重新截图。
        released_frames = False
        if 'screenshot_deque' in vars(self):
            deque_obj = vars(self)['screenshot_deque']
            if deque_obj:
                deque_obj.clear()
                released_frames = True
        if vars(self).get('image') is not None:
            self.image = None
            released_frames = True
        if released_frames:
            from module.base.resource import trim_process_memory
            trim_process_memory()

    def get_orientation(self):
        """获取屏幕方向，方向变化时触发底层控制回调。

        Returns:
            int: 屏幕方向角度（0, 90, 180, 270）。
        """
        o = super().get_orientation()

        if self.serial != 'azurpilot_android':
            self.on_orientation_change_maatouch()

        return o

    def stuck_record_add(self, button):
        """记录检测到的界面按钮或元素标识。

        Args:
            button: 按钮实例或名称标识。
        """
        self.detect_record.add(str(button))

    def stuck_record_clear(self):
        """清除卡死检测记录并重置所有防卡死定时器。"""
        self.detect_record = set()
        self.stuck_timer.reset()
        self.stuck_timer_long.reset()
        self._stuck_image_timer.clear()

    @contextmanager
    def stuck_timeout_override(self, image_stuck=None, long_wait=None, *, short_wait=None):
        """临时覆盖卡死检测的超时阈值，退出上下文后自动恢复。

        用于登录等待等已知会长时间保持静态画面的场景（如后台模拟器慢启动），
        避免 _stuck_image_timer 过早触发 GameStuckError 造成重启死循环。

        Args:
            image_stuck (int | float, optional): 截图无变化判卡死的时间上限，None 表示不修改。
            long_wait (int | float, optional): 长等待判卡死的时间上限，None 表示不修改。
            short_wait (int | float, optional): 普通等待判卡死的时间上限，None 表示不修改。

        Yields:
            None
        """
        overrides = []
        if image_stuck is not None:
            overrides.append((self._stuck_image_timer, self._stuck_image_timer.limit))
            self._stuck_image_timer.limit = image_stuck
        if long_wait is not None:
            overrides.append((self.stuck_timer_long, self.stuck_timer_long.limit))
            self.stuck_timer_long.limit = long_wait
        if short_wait is not None:
            overrides.append((self.stuck_timer, self.stuck_timer.limit))
            self.stuck_timer.limit = short_wait
        try:
            yield
        finally:
            for timer_obj, limit in overrides:
                timer_obj.limit = limit

    def _check_image_stuck(self):
        """检查截图是否长时间处于静止未变化状态。

        Raises:
            GameStuckError: 截图长时间未发生变化且游戏仍在运行。
            GameNotRunningError: 截图未发生变化且游戏进程已退出。
        """
        if self.image is None:
            return

        small = cv2.resize(self.image, (16, 16))
        fp = hash(small.tobytes())

        if self._prev_fingerprint is not None and fp == self._prev_fingerprint:
            self._stuck_image_timer.start()
            if self._stuck_image_timer.reached():
                show_function_call()
                logger.warning(f'[设备-卡死] 截图超过 {self._stuck_image_timer.limit}s 未变化')
                self.stuck_record_clear()
                if self.app_is_running():
                    raise GameStuckError('[设备-卡死] 截图未变化')
                else:
                    raise GameNotRunningError('[设备-卡死] 游戏已退出')
        else:
            self._prev_fingerprint = fp
            self._stuck_image_timer.clear()

    def stuck_record_check(self):
        """检查是否卡死（操作超时或长时间无有效截图操作）。

        Raises:
            GameStuckError: 游戏卡死。
            GameNotRunningError: 游戏已退出。
        """
        if not getattr(self, 'stuck_detection', True):
            return False

        reached = self.stuck_timer.reached()
        reached_long = self.stuck_timer_long.reached()

        if not reached:
            return False
        if not reached_long:
            for button in self.stuck_long_wait_list:
                if button in self.detect_record:
                    return False

        show_function_call()
        logger.warning('[设备-卡死] 等待时间过长')
        logger.warning(f'[设备-卡死] 等待中: {self.detect_record}')
        self.stuck_record_clear()

        if self.app_is_running():
            raise GameStuckError('[设备-卡死] 等待时间过长')
        else:
            raise GameNotRunningError('[设备-卡死] 游戏已退出')

    def handle_control_check(self, button):
        """控制前置检查，重置卡死记录并检测点击频率是否异常。

        Args:
            button: 即将点击或操作的按钮对象或操作名。
        """
        wait_control_interval(self)
        self.stuck_record_clear()
        self.click_record_add(button)
        self.click_record_check()

    def click_record_add(self, button):
        """将操作记录追加到最近点击队列中。

        Args:
            button: 按钮实例或操作标识。
        """
        self.click_record.append(str(button))

    def click_record_clear(self):
        """清空最近点击记录队列。"""
        self.click_record.clear()

    def click_record_remove(self, button):
        """从点击记录中移除指定按钮的所有记录。

        Args:
            button: 要移除的按钮对象。

        Returns:
            int: 移除的记录数量。
        """
        removed = 0
        for _ in range(self.click_record.maxlen):
            try:
                self.click_record.remove(str(button))
                removed += 1
            except ValueError:
                # 队列中已无该值
                break

        return removed

    def click_record_check(self):
        """检测连续 50 次同按钮操作或双按钮交替操作。

        已确认的状态推进由调用方通过 click_record_clear() 清理。
        地图滑动由 Camera 的位移确认和有界定位保护，不按按钮次数判定。

        Raises:
            GameTooManyClickError: 点击频率异常。
        """
        if not getattr(self, 'stuck_detection', True):
            return False
        if len(self.click_record) < 50:
            return
        record = list(self.click_record)[-50:]
        if any(name.startswith('MAP_SWIPE_') for name in record):
            return
        if all(name == record[0] for name in record):
            reason = f'按钮点击次数过多: {record[0]}'
        elif record[0] != record[1] and all(name == record[index % 2] for index, name in enumerate(record)):
            reason = f'两个按钮交替点击次数过多: {record[0]}, {record[1]}'
        else:
            return
        show_function_call()
        logger.warning(f'[设备-点击] {reason}')
        logger.warning(f'[设备-点击] 点击历史: {record}')
        self.click_record_clear()
        raise GameTooManyClickError(f'[设备-点击] {reason}')

    def disable_stuck_detection(self):
        """禁用卡死检测，用于半自动模式和调试场景。"""
        logger.info('[设备-检测] 禁用卡死检测')
        self.stuck_detection = False

    def app_start(self):
        """启动游戏应用。

        检查配置是否允许自动处理错误，执行账号恢复与画质设置同步后启动游戏并清空卡死记录。

        Raises:
            RequestHumanTakeover: 当未启用错误处理配置时抛出。
        """
        if not self.config.Error_HandleError:
            logger.critical('[Device] 错误 因 HandleError 已禁用，未能启动/停止应用')
            logger.critical('[Device] 请启用 Alas.Error.HandleError 或手动登录碧蓝航线')
            raise RequestHumanTakeover
        # 与推荐配置共用启动前流程：设备已连接，先恢复账号，再写配置，最后启动游戏。
        from module.api.account_service import restore_worker
        restore_worker(self.config.config_name, device=self)
        wait_for_stop = getattr(self, '_game_settings_wait_for_stop', False)
        self._game_settings_wait_for_stop = False
        if getattr(self.config, 'Emulator_GameSettings', False):
            from module.game_setting.player_prefs import apply_recommended_game_settings

            apply_recommended_game_settings(self, wait_for_stop=wait_for_stop)
        if getattr(self.config, 'Emulator_DisableChannelFloat', False):
            from module.game_setting.channel_float import disable_channel_float

            disable_channel_float(self, wait_for_stop=wait_for_stop)
        super().app_start()
        self.stuck_record_clear()
        self.click_record_clear()

    def app_stop(self):
        """停止游戏应用。

        检查配置是否允许自动处理错误，停止应用并清空卡死和点击记录。

        Raises:
            RequestHumanTakeover: 当未启用错误处理配置时抛出。
        """
        if not self.config.Error_HandleError:
            logger.critical('[Device] 错误 因 HandleError 已禁用，未能启动/停止应用')
            logger.critical('[Device] 请启用 Alas.Error.HandleError 或手动登录碧蓝航线')
            raise RequestHumanTakeover
        super().app_stop()
        if (getattr(self.config, 'Emulator_GameSettings', False)
                or getattr(self.config, 'Emulator_DisableChannelFloat', False)):
            self._game_settings_wait_for_stop = True
        self.stuck_record_clear()
        self.click_record_clear()
