"""NemuIpc 并发串行化、无死锁错误捕获、线程池终止与重启断连恢复回归测试。"""

import io
import logging
import os
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

# Device 导入先安装项目的 pkg_resources 兼容补丁；不构造真实设备或读取配置。
from module.device.device import Device
from module.device.method import nemu_ipc, pool, retry as retry_module
from module.exception import (
    EmulatorNotRunningError,
    GameNotRunningError,
    RequestHumanTakeover,
)
from module.os.map import OSMap


def _make_impl(lib):
    """不加载真实外部 DLL，构造隔离的 NemuIpcImpl 测试实例。"""
    impl = nemu_ipc.NemuIpcImpl.__new__(nemu_ipc.NemuIpcImpl)
    impl.nemu_folder = 'F:/mumu'
    impl.instance_id = 1
    impl.display_id = 0
    impl.version = '12.0'
    impl.ipc_dll = 'mock.dll'
    impl.lib = lib
    impl.connect_id = 1
    impl.width = 0
    impl.height = 0
    impl._executor = nemu_ipc._NemuSerialExecutor()
    impl._compatibility_verified = False
    return impl


class TestCaptureStdSafety(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(nemu_ipc, 'logger'))

    def test_capture_std_captures_large_output_without_pipe_deadlock(self):
        """写入超过 Windows 4KB 管道缓冲的 64KB 数据时，临时文件捕获不阻塞。"""
        payload = b'x' * (64 * 1024)
        err_payload = b'nemu_capture_display rpc error: 1722\r\n'
        with nemu_ipc.CaptureStd() as capture:
            os.write(sys.stdout.fileno(), payload)
            os.write(sys.stderr.fileno(), err_payload)
        self.assertEqual(capture.stdout, payload)
        self.assertEqual(capture.stderr, err_payload)

    def test_concurrent_capture_and_logging_never_close_stdout_or_deadlock(self):
        """多线程并发触发 CaptureNemuIpc 并持续向 stdout 写日志时不报错、不死锁。"""
        test_logger = logging.getLogger('test_capture_nemu_ipc_concurrency')
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False
        handler = logging.StreamHandler(sys.stdout)
        test_logger.addHandler(handler)
        self.addCleanup(test_logger.removeHandler, handler)

        errors = []
        stop = threading.Event()

        def log_loop():
            try:
                while not stop.is_set():
                    test_logger.warning('concurrent log line while capturing')
                    time.sleep(0.001)
            except BaseException as exc:
                errors.append(exc)

        def capture_worker():
            try:
                for _ in range(30):
                    with nemu_ipc.CaptureNemuIpc():
                        os.write(sys.stderr.fileno(), b'harmless stderr line\n')
                        time.sleep(0.001)
            except BaseException as exc:
                errors.append(exc)

        logger_thread = threading.Thread(target=log_loop, daemon=True)
        workers = [threading.Thread(target=capture_worker, daemon=True) for _ in range(4)]
        logger_thread.start()
        for worker in workers:
            worker.start()

        for worker in workers:
            worker.join(timeout=5)
        stop.set()
        logger_thread.join(timeout=2)

        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertFalse(logger_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(nemu_ipc.CaptureNemuIpc.instance)
        self.assertFalse(sys.stdout.closed)
        self.assertFalse(sys.stderr.closed)

    def test_capture_std_skips_cleanly_when_streams_lack_fileno(self):
        with patch.object(sys, 'stdout', io.StringIO()), patch.object(sys, 'stderr', io.StringIO()):
            with nemu_ipc.CaptureStd() as capture:
                print('memory stream')
        self.assertEqual(capture.stdout, b'')
        self.assertEqual(capture.stderr, b'')

    def test_capture_nemu_ipc_restores_lock_and_instance_on_exception(self):
        with self.assertRaises(RuntimeError):
            with nemu_ipc.CaptureNemuIpc():
                raise RuntimeError('inner error')

        self.assertIsNone(nemu_ipc.CaptureNemuIpc.instance)
        with nemu_ipc.CaptureNemuIpc() as second:
            self.assertTrue(second._owns_lock)
        self.assertIsNone(nemu_ipc.CaptureNemuIpc.instance)


class TestNemuIpcSerializationAndRecovery(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(retry_module.time, 'sleep'))
        self.enterContext(patch.object(retry_module, 'logger'))
        self.enterContext(patch.object(nemu_ipc, 'logger'))

    def test_blocked_c_call_never_allows_concurrent_reentry_and_recovers_to_offline(self):
        """模拟器关闭导致 C 调用长时间阻塞时，重试绝不并发重入 DLL，并在预算耗尽后抛离线异常。"""
        release_c_call = threading.Event()
        entered_c_call = threading.Event()
        state_lock = threading.Lock()
        active_calls = 0
        max_active_calls = 0
        total_calls = 0

        def slow_capture(connect_id, display_id, length, width_ptr, height_ptr, pixels_ptr):
            nonlocal active_calls, max_active_calls, total_calls
            with state_lock:
                active_calls += 1
                total_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
            entered_c_call.set()
            release_c_call.wait(timeout=5)
            with state_lock:
                active_calls -= 1
            return 1

        slow_capture.__name__ = 'nemu_capture_display'
        disconnected = []

        def fake_disconnect(connect_id):
            nonlocal active_calls, max_active_calls
            with state_lock:
                active_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
            disconnected.append(connect_id)
            with state_lock:
                active_calls -= 1
            return 0

        fake_disconnect.__name__ = 'nemu_disconnect'

        lib = Mock()
        lib.nemu_capture_display = slow_capture
        lib.nemu_disconnect = fake_disconnect
        impl = _make_impl(lib)
        impl._compatibility_verified = True

        # 缩短每轮重试超时以加速单元测试，验证串行锁与延迟断开机制
        with patch.object(nemu_ipc, 'retry_sleep', return_value=0.05):
            with self.assertRaises(EmulatorNotRunningError):
                impl.screenshot(timeout=0.05)

        self.assertTrue(entered_c_call.is_set())
        self.assertEqual(max_active_calls, 1)
        self.assertEqual(total_calls, 1)

        # 此时在途 C 调用仍在阻塞，disconnect 必须非阻塞登记延迟释放，绝不并发调 nemu_disconnect
        impl.disconnect(timeout=0.02)
        self.assertEqual(impl.connect_id, 0)
        self.assertEqual(disconnected, [])

        # 放行在途 C 调用后，应由同一后台线程安全执行延迟断开且不并发
        release_c_call.set()
        deadline = time.monotonic() + 2.0
        while not disconnected and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(disconnected, [1])
        self.assertEqual(max_active_calls, 1)

    def test_verified_session_skips_capture_std_redirection_on_failure(self):
        """已成功通信过的会话在模拟器关闭失败时，不再二次调用 C 函数或重定向全局 fd 1/2。"""
        calls = 0

        def failing_capture(connect_id, display_id, length, width_ptr, height_ptr, pixels_ptr):
            nonlocal calls
            calls += 1
            return 1

        failing_capture.__name__ = 'nemu_capture_display'
        lib = Mock()
        lib.nemu_capture_display = failing_capture
        lib.nemu_disconnect = Mock(return_value=0)
        lib.nemu_disconnect.__name__ = 'nemu_disconnect'
        lib.nemu_connect = Mock(return_value=1)
        lib.nemu_connect.__name__ = 'nemu_connect'
        impl = _make_impl(lib)
        impl._compatibility_verified = True

        with patch.object(nemu_ipc, 'CaptureNemuIpc') as capture_cls:
            with self.assertRaises(nemu_ipc.NemuIpcError):
                impl.get_resolution(on_thread=False)

        self.assertEqual(calls, 1)
        capture_cls.assert_not_called()

    def test_unverified_session_detects_old_mumu_incompatible_error(self):
        """首次未验证兼容时仍通过 CaptureNemuIpc 识别旧版 MuMu12 的 1783 不兼容错误。"""
        def incompatible_capture(connect_id, display_id, length, width_ptr, height_ptr, pixels_ptr):
            os.write(sys.stderr.fileno(), b'nemu_capture_display rpc error: 1783\r\n')
            return 1

        incompatible_capture.__name__ = 'nemu_capture_display'
        lib = Mock()
        lib.nemu_capture_display = incompatible_capture
        impl = _make_impl(lib)

        with self.assertRaises(RequestHumanTakeover) as caught:
            impl.screenshot(timeout=0.5)

        self.assertIsInstance(caught.exception.__cause__, nemu_ipc.NemuIpcIncompatible)

    def test_zero_resolution_raises_error_without_marking_verified(self):
        def zero_capture(connect_id, display_id, length, width_ptr, height_ptr, pixels_ptr):
            width_ptr.contents.value = 0
            height_ptr.contents.value = 0
            return 0

        zero_capture.__name__ = 'nemu_capture_display'
        lib = Mock()
        lib.nemu_capture_display = zero_capture
        impl = _make_impl(lib)

        with self.assertRaises(nemu_ipc.NemuIpcError):
            impl.get_resolution(on_thread=False)

        self.assertFalse(impl._compatibility_verified)

    def test_successful_get_resolution_marks_compatibility_verified(self):
        def ok_capture(connect_id, display_id, length, width_ptr, height_ptr, pixels_ptr):
            width_ptr.contents.value = 1280
            height_ptr.contents.value = 720
            return 0

        ok_capture.__name__ = 'nemu_capture_display'
        lib = Mock()
        lib.nemu_capture_display = ok_capture
        impl = _make_impl(lib)

        impl.get_resolution(on_thread=False)
        self.assertEqual((impl.width, impl.height), (1280, 720))
        self.assertTrue(impl._compatibility_verified)

    def test_device_release_resource_safely_releases_cached_nemu_ipc(self):
        device = Device.__new__(Device)
        impl = Mock()
        impl.disconnect.side_effect = RuntimeError('模拟器已退出')
        device.__dict__['nemu_ipc'] = impl

        # 释放时即便 disconnect 抛异常也不能向上传播，且必须删除缓存属性
        device.release_resource()

        impl.disconnect.assert_called_once_with()
        self.assertNotIn('nemu_ipc', device.__dict__)

    def test_device_release_resource_does_not_lazily_init_nemu_ipc(self):
        device = Device.__new__(Device)
        with patch.object(Device, 'nemu_ipc_release') as release:
            device.release_resource()
        release.assert_not_called()


class TestWorkerPoolKillSafety(unittest.TestCase):
    def test_killed_worker_is_not_readded_to_idle_workers(self):
        test_pool = pool.WorkerPool(pool_size=2)
        started = threading.Event()
        release = threading.Event()

        def blocked_job():
            started.set()
            release.wait(timeout=2)
            return 'done'

        job = test_pool.start_thread_soon(blocked_job)
        self.assertTrue(started.wait(timeout=1))
        worker = job.worker

        with self.assertRaises(pool.JobTimeout):
            job.get_or_kill(0.02)

        release.set()
        worker.thread.join(timeout=2)

        self.assertFalse(worker.thread.is_alive())
        self.assertNotIn(worker, test_pool.idle_workers)
        self.assertNotIn(worker, test_pool.all_workers)


class TestStrategicSearchDeviceExceptionPassthrough(unittest.TestCase):
    def test_strategic_search_propagates_offline_and_game_not_running(self):
        for error_type in (EmulatorNotRunningError, GameNotRunningError):
            with self.subTest(error=error_type.__name__):
                os_map = OSMap.__new__(OSMap)
                os_map.config = Mock()
                os_map.config.task = Mock(command='OpsiScheduling')
                os_map.device = Mock()
                os_map.handle_ash_beacon_attack = Mock()
                os_map.os_auto_search_run = Mock(side_effect=error_type('模拟器已断连'))
                os_map._auto_search_battle_count = 0

                drop = Mock()
                drop.count = 0
                stat_ctx = Mock()
                stat_ctx.__enter__ = Mock(return_value=drop)
                stat_ctx.__exit__ = Mock(return_value=False)
                os_map.stat = Mock()
                os_map.stat.new.return_value = stat_ctx

                with (
                    patch('module.os.map.opsi_drop_record', return_value='drop'),
                    patch('module.os.map.logger'),
                    self.assertRaises(error_type),
                ):
                    os_map.run_strategic_search()


if __name__ == '__main__':
    unittest.main()
