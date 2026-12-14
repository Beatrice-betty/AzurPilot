"""
MuMu 模拟器 IPC 通信方法。

通过进程间通信 (IPC) 直接与 MuMu 模拟器交互，实现高性能截图和触控操作。
使用 ctypes 加载 MuMu 的 nemu_ipc DLL，绕过 ADB 层直接调用模拟器内部接口，
截图延迟极低且无需网络传输。支持截图、点击、滑动和按键操作。
仅限 Windows 平台使用，需要 MuMu 模拟器支持 IPC 接口。
"""
import ctypes
import json
import os
import re
import sys
import tempfile
import threading
import time
from functools import partial

import cv2
import numpy as np

from module.base.decorator import cached_property, del_cached_property, has_cached_property
from module.base.timer import Timer
from module.base.utils import ensure_time
from module.config.deep import deep_get
from module.device.env import IS_WINDOWS
from module.device.method.retry import retry_backend, recover_unknown, retry_without_recovery
from module.device.method.minitouch import insert_swipe, random_rectangle_point
from module.device.method.pool import JobTimeout
from module.device.method.utils import retry_sleep
from module.device.platform import Platform
from module.exception import EmulatorNotRunningError, RequestHumanTakeover
from module.logger import logger


class NemuIpcIncompatible(Exception):
    pass


class NemuIpcError(Exception):
    pass


class CaptureStd:
    """捕获 Python 和 C 库写入进程 stdout/stderr 的输出。

    使用临时文件替代匿名管道重定向底层文件描述符，避免 Windows 4KB
    管道缓冲区写满或子进程/其它线程继承写端导致的永久死锁；同时不关闭
    或替换 ``sys.stdout`` / ``sys.stderr`` 对象本身，避免并发日志写入
    抛出 ``ValueError: I/O operation on closed file``。
    """

    def __init__(self):
        self.stdout = b''
        self.stderr = b''
        self._active = False
        self._fdout = None
        self._fderr = None
        self._old_stdout = None
        self._old_stderr = None
        self._tmp_out = None
        self._tmp_err = None

    @staticmethod
    def _safe_flush(stream):
        if stream is None:
            return
        try:
            stream.flush()
        except Exception:
            pass

    @staticmethod
    def _safe_fileno(stream):
        if stream is None:
            return None
        try:
            fd = stream.fileno()
        except Exception:
            return None
        return fd if isinstance(fd, int) and fd >= 0 else None

    def _restore_fds(self):
        if self._old_stdout is not None:
            try:
                os.dup2(self._old_stdout, self._fdout)
            except OSError:
                pass
            try:
                os.close(self._old_stdout)
            except OSError:
                pass
            self._old_stdout = None
        if self._old_stderr is not None:
            try:
                os.dup2(self._old_stderr, self._fderr)
            except OSError:
                pass
            try:
                os.close(self._old_stderr)
            except OSError:
                pass
            self._old_stderr = None

    def _close_temp_files(self):
        for attr in ('_tmp_out', '_tmp_err'):
            handle = getattr(self, attr, None)
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
                setattr(self, attr, None)

    def __enter__(self):
        self.stdout = b''
        self.stderr = b''
        fdout = self._safe_fileno(sys.stdout)
        fderr = self._safe_fileno(sys.stderr)
        if fdout is None or fderr is None:
            # 无控制台或自定义内存流环境没有底层文件描述符，安全跳过 C 层捕获
            return self
        self._fdout = fdout
        self._fderr = fderr
        try:
            self._safe_flush(sys.stdout)
            self._safe_flush(sys.stderr)
            self._tmp_out = tempfile.TemporaryFile()
            self._tmp_err = tempfile.TemporaryFile()
            self._old_stdout = os.dup(fdout)
            self._old_stderr = os.dup(fderr)
            os.dup2(self._tmp_out.fileno(), fdout)
            os.dup2(self._tmp_err.fileno(), fderr)
            self._active = True
        except OSError:
            self._restore_fds()
            self._close_temp_files()
            self._active = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._active:
            return
        try:
            self._safe_flush(sys.stdout)
            self._safe_flush(sys.stderr)
        finally:
            self._restore_fds()
            if self._tmp_out is not None:
                try:
                    self._tmp_out.seek(0)
                    self.stdout = self._tmp_out.read()
                except OSError:
                    self.stdout = b''
            if self._tmp_err is not None:
                try:
                    self._tmp_err.seek(0)
                    self.stderr = self._tmp_err.read()
                except OSError:
                    self.stderr = b''
            self._close_temp_files()
            self._active = False


class CaptureNemuIpc(CaptureStd):
    instance = None
    _lock = threading.Lock()

    def __init__(self):
        super().__init__()
        self._owns_lock = False

    def is_capturing(self):
        """
        仅在最顶层包装器中捕获，避免嵌套捕获。
        如果已有捕获正在进行，当前实例不做任何操作。
        """
        cls = self.__class__
        return isinstance(cls.instance, cls) and cls.instance != self

    def __enter__(self):
        # 非阻塞获取全局捕获锁：避免并发线程或嵌套进入时互相覆盖全局 fd 1/2
        if not self._lock.acquire(blocking=False):
            return self
        self._owns_lock = True
        try:
            super().__enter__()
            CaptureNemuIpc.instance = self
            return self
        except BaseException:
            CaptureNemuIpc.instance = None
            self._owns_lock = False
            self._lock.release()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._owns_lock:
            return
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            # 必须先完成 fd 还原再清空 instance 与释放锁，消除并发竞态窗口
            CaptureNemuIpc.instance = None
            self._owns_lock = False
            self._lock.release()

        if exc_type is None:
            self.check_stdout()
            self.check_stderr()

    def check_stdout(self):
        if not self.stdout:
            return
        logger.info(f'[设备-NemuIpc] NemuIpc标准输出: {self.stdout}')

    def check_stderr(self):
        if not self.stderr:
            return
        logger.error(f'[设备-NemuIpc] NemuIpc标准错误: {self.stderr}')

        # 调用了旧版本的 MuMu12
        # 在 3.4.0 上测试
        # b'nemu_capture_display rpc error: 1783\r\n'
        # 在 3.7.3 上测试
        # b'nemu_capture_display rpc error: 1745\r\n'
        if b'error: 1783' in self.stderr or b'error: 1745' in self.stderr:
            raise NemuIpcIncompatible(
                f'NemuIpc requires MuMu12 version >= 3.8.13, please check your version')
        # contact_id 不正确
        # b'nemu_capture_display cannot find rpc connection\r\n'
        if b'cannot find rpc connection' in self.stderr:
            raise NemuIpcError(self.stderr)
        # 模拟器已停止运行
        # b'nemu_capture_display rpc error: 1722\r\n'
        # MuMuVMMSVC.exe 已停止运行
        # b'nemu_capture_display rpc error: 1726\r\n'
        # 暂无已知处理方式
        if b'error: 1722' in self.stderr or b'error: 1726' in self.stderr:
            raise NemuIpcError('Emulator instance is probably dead')


class _NemuSerialExecutor:
    """单个 NemuIpcImpl 实例专属的串行调用执行器。

    保证同一时刻最多只有 1 个线程进入 MuMu 原生 C DLL，绝不使用
    ``PyThreadState_SetAsyncExc`` 异步强杀正在执行 C 调用或清理资源的线程。
    正常路径复用单个后台 daemon 线程（空闲后自动退出）；若某次调用在 C 层
    阻塞超时，后续调用在获取串行锁时直接按自身预算超时抛出 ``JobTimeout``，
    既不并发重入 C DLL，也不耗尽全局线程池。
    """

    IDLE_TIMEOUT = 10.0

    def __init__(self):
        self._call_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._wakeup = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending = None
        self._pending_disconnects: list[tuple] = []

    def _ensure_worker_locked(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._wakeup.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name='NemuIpc worker',
            daemon=True,
        )
        self._thread.start()

    def _dispatch_locked(self, func, args):
        """调用方必须已持有 ``_call_lock``，并由后台线程在结束后统一释放。"""
        done = threading.Event()
        outcome = [None, None]
        try:
            with self._state_lock:
                self._ensure_worker_locked()
                self._pending = (func, args, done, outcome)
                self._wakeup.set()
        except BaseException:
            self._call_lock.release()
            raise
        return done, outcome

    def _drain_pending_disconnects_and_release(self):
        """排空延迟断开队列并原子释放串行锁，消除登记与释放之间的并发空窗。"""
        while True:
            with self._state_lock:
                if self._pending_disconnects:
                    disconnect_fn, connect_id = self._pending_disconnects.pop(0)
                else:
                    self._call_lock.release()
                    return
            try:
                disconnect_fn(connect_id)
            except Exception as exc:
                logger.warning(
                    f'[设备-NemuIpc] 延迟断开旧连接 {connect_id} 失败，已忽略: {exc}'
                )

    def _loop(self):
        while True:
            if not self._wakeup.wait(timeout=self.IDLE_TIMEOUT):
                with self._state_lock:
                    if self._pending is None and not self._pending_disconnects:
                        self._thread = None
                        return
                continue
            with self._state_lock:
                item = self._pending
                self._pending = None
                self._wakeup.clear()
            if item is None:
                continue
            func, args, done, outcome = item
            try:
                outcome[0] = func(*args)
            except BaseException as exc:
                outcome[1] = exc
            finally:
                self._drain_pending_disconnects_and_release()
                done.set()

    def schedule_disconnect(self, disconnect_fn, connect_id):
        """登记待释放连接，若串行锁恰好空闲则立刻在后台执行断开。"""
        with self._state_lock:
            self._pending_disconnects.append((disconnect_fn, connect_id))
        if self._call_lock.acquire(blocking=False):
            self._dispatch_locked(lambda: None, ())

    def submit(self, func, *args, timeout=0.5):
        budget = max(float(timeout), 0.0)
        deadline = time.monotonic() + budget
        if not self._call_lock.acquire(timeout=budget):
            raise JobTimeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._drain_pending_disconnects_and_release()
            raise JobTimeout

        done, outcome = self._dispatch_locked(func, args)
        if not done.wait(timeout=remaining):
            raise JobTimeout
        if outcome[1] is not None:
            raise outcome[1]
        return outcome[0]

    def disconnect(self, disconnect_fn, connect_id, timeout=0.5):
        """串行断开连接；若上一笔 C 调用仍在阻塞，则延后至其返回后安全断开。"""
        budget = max(float(timeout), 0.0)
        deadline = time.monotonic() + budget
        if not self._call_lock.acquire(timeout=budget):
            self.schedule_disconnect(disconnect_fn, connect_id)
            logger.warning(
                f'[设备-NemuIpc] 上一次 IPC 调用尚未返回，已登记延迟断开连接 {connect_id}'
            )
            return
        remaining = deadline - time.monotonic()
        done, outcome = self._dispatch_locked(disconnect_fn, (connect_id,))
        if remaining <= 0 or not done.wait(timeout=remaining):
            raise JobTimeout
        if outcome[1] is not None:
            raise outcome[1]


def _retry_recover(self, error, trial):
    if isinstance(error, NemuIpcIncompatible):
        logger.error(error)
        return None
    if isinstance(error, JobTimeout):
        logger.warning(f'[设备-NemuIpc] 调用超时，重试: {trial}')
        return retry_without_recovery
    if isinstance(error, NemuIpcError):
        logger.error(error)
        return self.reconnect
    return recover_unknown(error)


def _screenshot_retry_timeout(trial, args, kwargs):
    # 保留截图重试时 0.5 → 0.5 → 1 → 3 → 3 秒的超时阶梯。
    timeout = retry_sleep(trial)
    if timeout > 0:
        kwargs['timeout'] = timeout


retry = partial(retry_backend, recover=_retry_recover, label='设备-NemuIpc')


class NemuIpcImpl:
    def __init__(self, nemu_folder: str, instance_id: int, display_id: int = 0, version: str = None):
        """
        Args:
            nemu_folder: MuMu12 安装路径，例如 E:/ProgramFiles/MuMuPlayer-12.0
            instance_id: 模拟器实例 ID，从 0 开始
            display_id: 如果未启用后台挂机保活，始终为 0
            version: 模拟器实例版本，如 '15.0'，来自实例名（MuMuPlayer-15.0-0）。
                未提供时从 vms 目录名自动推断，用于选择匹配版本的 IPC SDK。
                版本不匹配时（如用 12.0 的 DLL 连 15.0 实例）调用会失效。
        """
        self.nemu_folder: str = nemu_folder
        self.instance_id: int = instance_id
        self.display_id: int = display_id

        if version is None:
            version = self.detect_version(nemu_folder, instance_id)
        self.version: str = version

        # 尝试从多个路径加载 DLL，实例版本的 SDK 优先
        list_dll = []
        if version:
            # MuMu15 及后续版本：nx_device/<版本>/shell/sdk
            list_dll.append(os.path.abspath(os.path.join(
                nemu_folder, f'./nx_device/{version}/shell/sdk/external_renderer_ipc.dll')))
        # 兜底：探测 nx_device 下其余版本的 SDK（按版本号降序，优先新版本），
        # 覆盖单装 15.0 等未在下方硬编码的版本
        try:
            others = []
            for name in os.listdir(os.path.join(nemu_folder, 'nx_device')):
                if re.match(r'\d+\.\d+$', name) and name != version:
                    others.append(name)
            others.sort(key=lambda s: float(s), reverse=True)
            list_dll += [
                os.path.abspath(os.path.join(nemu_folder, f'./nx_device/{name}/shell/sdk/external_renderer_ipc.dll'))
                for name in others
            ]
        except OSError:
            pass
        list_dll += [
            # MuMuPlayer12
            os.path.abspath(os.path.join(nemu_folder, './shell/sdk/external_renderer_ipc.dll')),
            # MuMuPlayer12 5.0（未被上方探测覆盖时的兜底）
            os.path.abspath(os.path.join(nemu_folder, './nx_device/12.0/shell/sdk/external_renderer_ipc.dll')),
            # MuMuPlayer12 6.0
            os.path.abspath(os.path.join(nemu_folder, './nx_main/sdk/external_renderer_ipc.dll')),
        ]

        self.lib = None
        for ipc_dll in list_dll:
            if not os.path.exists(ipc_dll):
                continue
            try:
                self.lib = ctypes.CDLL(ipc_dll)
                break
            except OSError as e:
                logger.error(e)
                logger.error(f'ipc_dll={ipc_dll} 存在，但无法加载')
                continue
        if self.lib is None:
            # 未找到
            raise NemuIpcIncompatible(
                f'NemuIpc requires MuMu12 version >= 3.8.13, please check your version. '
                f'None of the following path exists: {list_dll}')
        # 成功
        logger.info(
            f'[设备-NemuIpc] NemuIpcImpl init, '
            f'nemu_folder={nemu_folder}, '
            f'ipc_dll={ipc_dll}, '
            f'instance_id={instance_id}, '
            f'version={version}, '
            f'display_id={display_id}'
        )
        self.ipc_dll: str = ipc_dll
        self.connect_id: int = 0
        self.width = 0
        self.height = 0
        self._executor = _NemuSerialExecutor()
        self._compatibility_verified: bool = False

    def _get_executor(self) -> _NemuSerialExecutor:
        executor = self.__dict__.get('_executor')
        if executor is None:
            executor = _NemuSerialExecutor()
            self._executor = executor
        return executor

    @staticmethod
    def detect_version(nemu_folder: str, instance_id: int):
        """
        从 vms 目录名推断实例版本。

        目录命名如 MuMuPlayer-15.0-0 / MuMuPlayer-12.0-1 / YXArkNights-12.0-1，
        尾部数字为实例 ID，与 instance_id 对应。

        Returns:
            str: 版本号如 '15.0'，推断失败返回 None
        """
        try:
            names = os.listdir(os.path.join(nemu_folder, 'vms'))
        except OSError:
            return None
        for name in names:
            res = re.match(rf'.*-(\d+\.\d+)-{instance_id}$', name)
            if res:
                return res.group(1)
        return None

    def connect(self, on_thread=True):
        if self.connect_id > 0:
            return

        if on_thread:
            connect_id = self.run_func(
                self.lib.nemu_connect,
                self.nemu_folder, self.instance_id
            )
        else:
            connect_id = self.lib.nemu_connect(self.nemu_folder, self.instance_id)
        if connect_id == 0:
            raise NemuIpcError(
                '连接失败，请检查 nemu_folder 是否正确以及模拟器是否正在运行'
            )

        self.connect_id = connect_id
        # logger.info(f'NemuIpc connected: {self.connect_id}')

    @retry(on_exhausted=EmulatorNotRunningError)
    def connect_with_retry(self, on_thread=True):
        self.connect(on_thread=on_thread)

    def disconnect(self, timeout=0.5):
        if self.connect_id == 0:
            return

        connect_id = self.connect_id
        self.connect_id = 0
        try:
            self._get_executor().disconnect(
                self.lib.nemu_disconnect,
                connect_id,
                timeout=timeout,
            )
        except JobTimeout:
            logger.warning(
                f'[设备-NemuIpc] 断开连接 {connect_id} 超时，已在后台继续清理'
            )

    def reconnect(self):
        self.disconnect()
        self.connect()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()

    def _invoke_with_error_check(self, func, *args):
        result = func(*args)
        err = False
        func_name = getattr(func, '__name__', '')
        if func_name == '_screenshot':
            pass
        elif func_name == 'nemu_connect':
            if result == 0:
                err = True
        else:
            if result > 0:
                err = True
        # 获取标准输出中实际的错误信息：
        # 仅在尚未确认 MuMu 版本兼容前使用 CaptureNemuIpc 探测（区分旧版 1783/1745）；
        # 已正常通信过的会话断连后无需重复调用 C 接口及重定向全局 fd 1/2，
        # 直接交由上层 NemuIpcError -> EmulatorNotRunningError 恢复。
        if err:
            logger.warning(f'调用失败 {func_name}, result={result}')
            if not self.__dict__.get('_compatibility_verified', False) and func_name != 'nemu_disconnect':
                with CaptureNemuIpc():
                    func(*args)
        return result

    def run_func(self, func, *args, on_thread=True, timeout=0.5):
        """
        Args:
            func: 要调用的同步函数
            *args:
            on_thread: 为 True 时在串行后台线程上运行 func
            timeout:

        Raises:
            JobTimeout: 函数调用超时时抛出
            NemuIpcIncompatible:
            NemuIpcError
        """
        if on_thread:
            # nemu_ipc 在模拟器关闭/卡死时可能阻塞，通过实例专属串行执行器限时等待，
            # 既防止主线程卡死，又杜绝异步强杀与并发重入同一 C DLL 连接句柄。
            return self._get_executor().submit(
                self._invoke_with_error_check, func, *args, timeout=timeout
            )
        return self._invoke_with_error_check(func, *args)

    def get_resolution(self, on_thread=True):
        """
        获取模拟器分辨率，会设置 `self.width` 和 `self.height`。
        """
        if self.connect_id == 0:
            self.connect()

        width_ptr = ctypes.pointer(ctypes.c_int(0))
        height_ptr = ctypes.pointer(ctypes.c_int(0))
        nullptr = ctypes.POINTER(ctypes.c_int)()

        ret = self.run_func(
            self.lib.nemu_capture_display,
            self.connect_id, self.display_id, 0, width_ptr, height_ptr, nullptr,
            on_thread=on_thread
        )
        if ret > 0:
            raise NemuIpcError('nemu_capture_display failed during get_resolution()')
        width = width_ptr.contents.value
        height = height_ptr.contents.value
        if width <= 0 or height <= 0:
            raise NemuIpcError(f'nemu_capture_display returned invalid resolution: {width}x{height}')
        self.width = width
        self.height = height
        self._compatibility_verified = True

    def _screenshot(self):
        if self.connect_id == 0:
            self.connect(on_thread=False)
        self.get_resolution(on_thread=False)

        width_ptr = ctypes.pointer(ctypes.c_int(self.width))
        height_ptr = ctypes.pointer(ctypes.c_int(self.height))
        length = self.width * self.height * 4
        pixels_pointer = ctypes.pointer((ctypes.c_ubyte * length)())

        ret = self.lib.nemu_capture_display(
            self.connect_id, self.display_id, length, width_ptr, height_ptr, pixels_pointer,
        )
        if ret > 0:
            raise NemuIpcError('nemu_capture_display failed during screenshot()')

        # 返回 pixels_pointer 而非 image，避免通过 job 传递图像对象
        return pixels_pointer

    @retry(on_exhausted=EmulatorNotRunningError, before_attempt=_screenshot_retry_timeout)
    def screenshot(self, timeout=0.5):
        """
        Args:
            timeout: 调用 nemu_ipc 的超时时间（秒）。
                会被 `@retry` 动态延长。

        Returns:
            np.ndarray: RGBA 色彩空间的图像数组。
                注意图像是上下颠倒的。
        """
        if self.connect_id == 0:
            self.connect()

        pixels_pointer = self.run_func(self._screenshot, timeout=timeout)

        # image = np.ctypeslib.as_array(pixels_pointer, shape=(self.height, self.width, 4))
        image = np.ctypeslib.as_array(pixels_pointer.contents).reshape((self.height, self.width, 4))
        return image

    @retry(on_exhausted=EmulatorNotRunningError,
           passthrough=(ctypes.ArgumentError, TypeError, ValueError, OverflowError))
    def down(self, x, y):
        """
        触摸按下，连续的触摸按下会被视为滑动。
        """
        if self.connect_id == 0:
            self.connect()

        # click/drag/swipe 的坐标来自 numpy（np.int64），而 nemu 的函数没有声明
        # argtypes，ctypes 无法转换 numpy 标量，会抛
        # ArgumentError: Don't know how to convert parameter 3；被 retry 包装成
        # EmulatorNotRunningError 后 Alas 会误判为掉线并重启模拟器。
        # 这里统一转成 Python int；None / nan / inf 之类的无效坐标会抛
        # TypeError / ValueError / OverflowError，由 retry 包装按「调用方参数错误」
        # 直接抛出，同样不会触发模拟器重启。
        x, y = int(x), int(y)

        ret = self.run_func(
            self.lib.nemu_input_event_touch_down,
            self.connect_id, self.display_id, x, y
        )
        if ret > 0:
            raise NemuIpcError('nemu_input_event_touch_down failed')
        self._compatibility_verified = True

    @retry(on_exhausted=EmulatorNotRunningError,
           passthrough=(ctypes.ArgumentError, TypeError, ValueError, OverflowError))
    def up(self):
        """
        触摸抬起。
        """
        if self.connect_id == 0:
            self.connect()

        ret = self.run_func(
            self.lib.nemu_input_event_touch_up,
            self.connect_id, self.display_id
        )
        if ret > 0:
            raise NemuIpcError('nemu_input_event_touch_up failed')
        self._compatibility_verified = True

    @staticmethod
    def serial_to_id(serial: str):
        """
        从 serial 推断实例 ID。
        例如:
            "127.0.0.1:16384" -> 0
            "127.0.0.1:16416" -> 1
            端口 16414 到 16418 -> 1

        Returns:
            int: instance_id，推断失败时返回 None
        """
        try:
            port = int(serial.split(':')[1])
        except (IndexError, ValueError):
            return None
        index, offset = divmod(port - 16384 + 16, 32)
        offset -= 16
        if 0 <= index < 32 and offset in [-2, -1, 0, 1, 2]:
            return index
        else:
            return None


class NemuIpc(Platform):
    _screenshot_interval = Timer(0.1)

    @cached_property
    def nemu_ipc(self) -> NemuIpcImpl:
        """
        初始化 nemu ipc 实现。
        """
        # 优先使用已有设置
        if self.config.EmulatorInfo_path:
            folder = os.path.abspath(os.path.join(self.config.EmulatorInfo_path, '../../'))
            index = NemuIpcImpl.serial_to_id(self.serial)
            if index is not None:
                try:
                    return NemuIpcImpl(
                        nemu_folder=folder,
                        instance_id=index,
                        display_id=0
                    ).__enter__()
                except (NemuIpcIncompatible, NemuIpcError, JobTimeout) as e:
                    logger.error(e)
                    logger.error('[设备-NemuIpc] 模拟器信息不正确')

        # 搜索模拟器实例
        # 例如 E:\ProgramFiles\MuMuPlayer-12.0\shell\MuMuPlayer.exe
        # 安装路径为 E:\ProgramFiles\MuMuPlayer-12.0
        if self.emulator_instance is None:
            logger.error('[设备-NemuIpc] 无法使用 NemuIpc，因为未找到模拟器实例')
            raise RequestHumanTakeover
        if 'MuMuPlayerGlobal' in self.emulator_instance.path:
            logger.info(f'[设备-NemuIpc] nemu_ipc 在 MuMuPlayerGlobal 上不可用, {self.emulator_instance.path}')
            raise RequestHumanTakeover
        try:
            # 实例名带版本号（MuMuPlayer-15.0-0），用于选择匹配版本的 IPC SDK
            res = re.search(r'-(\d+\.\d+)-\d+$', self.emulator_instance.name)
            impl = NemuIpcImpl(
                nemu_folder=self.emulator_instance.emulator.abspath('../'),
                instance_id=self.emulator_instance.MuMuPlayer12_id,
                display_id=0,
                version=res.group(1) if res else None,
            )
            impl.connect_with_retry()
            return impl
        except (NemuIpcIncompatible, NemuIpcError, JobTimeout) as e:
            logger.error(e)
            logger.error('[设备-NemuIpc] 无法初始化NemuIpc')
            raise RequestHumanTakeover

    def nemu_ipc_available(self) -> bool:
        if not IS_WINDOWS:
            return False
        if not self.is_mumu_family:
            return False
        if self.nemud_player_version == '':
            # >= 4.0 的版本在 getprop 中没有信息
            # 尝试初始化 nemu_ipc 来做最终检查
            pass
        else:
            # 有版本信息，可能是 MuMu6 或 MuMu12 3.x 版本
            if self.nemud_app_keep_alive == '':
                # 属性为空，可能是 MuMu6 或 MuMu12 < 3.5.6 版本
                return False
        try:
            _ = self.nemu_ipc
        except RequestHumanTakeover:
            return False
        return True

    @staticmethod
    def check_mumu_app_keep_alive_400(file):
        """
        在版本 >= 4.0 时从模拟器配置中检查 app_keep_alive。

        Args:
            file: E:/ProgramFiles/MuMuPlayer-12.0/vms/MuMuPlayer-12.0-1/config/customer_config.json

        Returns:
            bool: 是否成功读取文件
        """
        # 例如 E:\ProgramFiles\MuMuPlayer-12.0\shell\MuMuPlayer.exe
        # 配置路径为 E:\ProgramFiles\MuMuPlayer-12.0\vms\MuMuPlayer-12.0-1\config\customer_config.json
        try:
            with open(file, mode='r', encoding='utf-8') as f:
                s = f.read()
                data = json.loads(s)
        except FileNotFoundError:
            logger.warning(f'[设备-NemuIpc] 检查 check_mumu_app_keep_alive 失败，文件 {file} 不存在')
            return False
        value = deep_get(data, keys='customer.app_keptlive', default=None)
        logger.attr('customer.app_keptlive', value)
        if str(value).lower() == 'true':
            # https://mumu.163.com/help/20230802/35047_1102450.html
            logger.critical('[设备-NemuIpc] 请在MuMu模拟器设置内关闭 "后台挂机时保活运行"')
            raise RequestHumanTakeover
        return True

    def check_mumu_app_keep_alive(self):
        if not self.is_mumu_over_version_400:
            return super().check_mumu_app_keep_alive()

        # 优先使用已有设置
        if self.config.EmulatorInfo_path:
            index = NemuIpcImpl.serial_to_id(self.serial)
            if index is not None:
                folder = os.path.abspath(os.path.join(self.config.EmulatorInfo_path, '../../'))
                # 实例目录名含版本号（MuMuPlayer-15.0-0 / MuMuPlayer-12.0-1），不能硬编码 12.0
                version = NemuIpcImpl.detect_version(folder, index) or '12.0'
                file = os.path.abspath(os.path.join(
                    folder, f'./vms/MuMuPlayer-{version}-{index}/configs/customer_config.json'))
                if self.check_mumu_app_keep_alive_400(file):
                    return True

        # 搜索模拟器实例
        if self.emulator_instance is None:
            logger.warning('[设备-NemuIpc] 检查 check_mumu_app_keep_alive 失败，因为 emulator_instance 为 None')
            return False
        name = self.emulator_instance.name
        file = self.emulator_instance.mumu_vms_config('customer_config.json')
        if self.check_mumu_app_keep_alive_400(file):
            return True

        return False

    def nemu_ipc_release(self):
        try:
            if has_cached_property(self, 'nemu_ipc'):
                self.nemu_ipc.disconnect()
        except Exception as e:
            logger.warning(f'[设备-NemuIpc] 释放 nemu_ipc 失败，已忽略: {e}')
        finally:
            del_cached_property(self, 'nemu_ipc')
            logger.info('[设备-NemuIpc] nemu_ipc已释放')

    def screenshot_nemu_ipc(self):
        """
        通过 NemuIpc 截取模拟器屏幕画面。

        Returns:
            np.ndarray: RGB 色彩空间的图像数组。
        """
        image = self.nemu_ipc.screenshot()

        image = cv2.cvtColor(image, cv2.COLOR_RGBA2RGB)
        cv2.flip(image, 0, dst=image)
        return image

    def click_nemu_ipc(self, x, y):
        """
        通过 NemuIpc 模拟点击指定坐标。

        Args:
            x: 点击横坐标。
            y: 点击纵坐标。
        """
        down = ensure_time((0.010, 0.020))
        self.nemu_ipc.down(x, y)
        self.sleep(down)
        self.nemu_ipc.up()
        self.sleep(0.050 - down)

    def long_click_nemu_ipc(self, x, y, duration=1.0):
        """
        通过 NemuIpc 模拟长按指定坐标。

        Args:
            x: 长按横坐标。
            y: 长按纵坐标。
            duration: 长按持续时间（秒）。
        """
        self.nemu_ipc.down(x, y)
        self.sleep(duration)
        self.nemu_ipc.up()
        self.sleep(0.050)

    def swipe_nemu_ipc(self, p1, p2):
        """
        通过 NemuIpc 模拟平滑滑动操作。

        Args:
            p1: 滑动起点坐标 (x, y)。
            p2: 滑动终点坐标 (x, y)。
        """
        points = insert_swipe(p0=p1, p3=p2)

        for point in points:
            self.nemu_ipc.down(*point)
            self.sleep(0.010)

        self.nemu_ipc.up()
        self.sleep(0.050)

    def drag_nemu_ipc(self, p1, p2, point_random=(-10, -10, 10, 10), hold_duration=0.0):
        """
        通过 NemuIpc 模拟拖拽操作。

        Args:
            p1: 拖拽起始坐标 (x, y)。
            p2: 拖拽释放坐标 (x, y)。
            point_random: 起止坐标的随机偏移范围。
            hold_duration: 到达终点后的按住停顿时间（秒）。
        """
        p1 = np.array(p1) - random_rectangle_point(point_random)
        p2 = np.array(p2) - random_rectangle_point(point_random)
        points = insert_swipe(p0=p1, p3=p2, speed=20)

        for point in points:
            self.nemu_ipc.down(*point)
            self.sleep(0.010)

        self.nemu_ipc.down(*p2)
        self.sleep(0.140)
        self.nemu_ipc.down(*p2)
        self.sleep(0.140)

        hold_duration = ensure_time(hold_duration) - 0.28
        if hold_duration > 0:
            self.nemu_ipc.down(*p2)
            self.sleep(hold_duration)

        self.nemu_ipc.up()
        self.sleep(0.050)
