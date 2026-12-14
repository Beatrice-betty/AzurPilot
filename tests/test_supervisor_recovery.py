"""父进程 Worker 监督恢复、MuMu12 单实例精准硬杀、内存预警与 alas.py 盲区修复回归测试。"""

import json
import queue
import threading
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module.device.connection import AdbError, AdbTimeout
from rich.text import Text

from alas import RESTART_EMULATOR_OP_TIMEOUT, AzurLaneAutoScript
from module.device.env import IS_WINDOWS
from module.exception import EmulatorNotRunningError, EmulatorOpBusy, RequestHumanTakeover
from module.runtime import worker_events
from module.runtime.process_manager import ProcessManager
from module.runtime.setting import State
from module.runtime.supervisor import (
    MemoryPressureMonitor,
    compute_backoff,
    is_task_sensitive,
    notify_supervisor_recovery,
    read_instance_supervisor_config,
)
from module.runtime.worker_events import (
    ExitEvent,
    HeartbeatEvent,
    TaskEvent,
    WorkerHeartbeatMode,
    WorkerResult,
    heartbeat,
    is_policy_stop,
    mark_policy_stop,
)
from module.server_checker import ServerChecker

if IS_WINDOWS:
    from module.device.platform import platform_windows
    from module.device.platform.emulator_windows import Emulator
    from module.device.platform.platform_windows import PlatformWindows


class TestWorkerEventsAndHeartbeat(unittest.TestCase):
    def setUp(self):
        self.addCleanup(worker_events.initialize, None, None)

    def test_heartbeat_throttles_same_mode_but_flushes_mode_switch(self):
        out = queue.Queue()
        worker_events.initialize(out.put, "run-1")

        self.assertTrue(heartbeat(WorkerHeartbeatMode.ACTIVE, "shot1", min_interval=60.0))
        self.assertFalse(heartbeat(WorkerHeartbeatMode.ACTIVE, "shot2", min_interval=60.0))
        # 模式切换必须绕过节流立即发送
        self.assertTrue(heartbeat(WorkerHeartbeatMode.IDLE_WAIT, "wait_until", min_interval=60.0))
        self.assertFalse(heartbeat(WorkerHeartbeatMode.IDLE_WAIT, "wait_until", min_interval=60.0))
        self.assertTrue(heartbeat(WorkerHeartbeatMode.ACTIVE, "resumed", min_interval=60.0))

        events = []
        while not out.empty():
            events.append(out.get_nowait())
        self.assertEqual(
            events,
            [
                HeartbeatEvent("run-1", WorkerHeartbeatMode.ACTIVE, "shot1"),
                HeartbeatEvent("run-1", WorkerHeartbeatMode.IDLE_WAIT, "wait_until"),
                HeartbeatEvent("run-1", WorkerHeartbeatMode.ACTIVE, "resumed"),
            ],
        )

    def test_policy_stop_marker_and_immediate_emit(self):
        out = queue.Queue()
        worker_events.initialize(out.put, "run-2")
        self.assertFalse(is_policy_stop())

        mark_policy_stop("watchdog_disabled", emit_immediately=True)
        self.assertTrue(is_policy_stop())
        self.assertEqual(out.get_nowait(), ExitEvent("run-2", WorkerResult.STOPPED_BY_POLICY))

    def test_run_process_publishes_stopped_by_policy_on_marked_system_exit(self):
        out = queue.Queue()

        def fail_by_policy(*_):
            mark_policy_stop("sensitive_task:OpsiCrossMonth")
            raise SystemExit(1)

        with patch.object(ProcessManager, "_run_process", side_effect=fail_by_policy), \
                patch("module.runtime.process_manager.set_file_logger"), \
                patch("module.runtime.process_manager.set_func_logger"), \
                patch("module.runtime.process_manager.prepare_statistics"), \
                patch("module.runtime.process_manager.logger"):
            with self.assertRaises(SystemExit) as caught:
                ProcessManager.run_process("test", "alas", out, run_id="run-p")

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(out.get_nowait(), ExitEvent("run-p", WorkerResult.STOPPED_BY_POLICY))


class TestProcessManagerSupervisor(unittest.TestCase):
    def setUp(self):
        self.original_manager = State.manager
        self.original_registry = State.process_registry
        self.original_clearup = State._clearup
        self.original_restart_requested = State._restart_requested
        self.original_processes = ProcessManager._processes
        self.original_lifecycle_locks = ProcessManager._lifecycle_locks
        State.manager = Mock()
        State.manager.Queue.side_effect = queue.Queue
        State.manager.Event.side_effect = threading.Event
        State.process_registry = {}
        State._clearup = False
        State._restart_requested = False
        ProcessManager._processes = {}
        ProcessManager._lifecycle_locks = {}
        self.manager = ProcessManager.get_manager("alas")
        self.manager.started_func = "alas"
        self.manager.run_id = "run-1"
        self.manager._run_started_at = time.monotonic()
        self.manager._last_heartbeat_at = self.manager._run_started_at
        self.manager._heartbeat_mode = WorkerHeartbeatMode.ACTIVE
        self.manager.SUPERVISOR_BACKOFF_SCHEDULE = (0.01, 0.02, 0.03)
        self.addCleanup(self.manager.cancel_supervisor, manual_stop=True)

    def tearDown(self):
        State.manager = self.original_manager
        State.process_registry = self.original_registry
        State._clearup = self.original_clearup
        State._restart_requested = self.original_restart_requested
        ProcessManager._processes = self.original_processes
        ProcessManager._lifecycle_locks = self.original_lifecycle_locks

    @staticmethod
    def sample_cfg(**overrides):
        base = {
            "handle_error": True,
            "low_push_mode": False,
            "one_push_config": "provider: null",
            "strict_restart": False,
            "heartbeat_timeout": 300.0,
            "memory_restart_enable": False,
            "emulator_memory_limit_mb": 0.0,
            "system_memory_limit_percent": 90.0,
            "memory_over_limit_duration": 60.0,
            "emulator_type": "MuMuPlayer12",
            "emulator_name": "MuMuPlayer-12.0-0",
            "emulator_path": "F:/mumu/shell/MuMuPlayer.exe",
            "emulator_serial": "127.0.0.1:16384",
            "raw_data": {},
        }
        base.update(overrides)
        return base

    def test_stopped_by_policy_keeps_error_ui_state_and_blocks_recovery(self):
        self.manager.exit_result = WorkerResult.STOPPED_BY_POLICY
        self.assertEqual(self.manager.state, 3)

        dead = SimpleNamespace(exitcode=1, is_alive=lambda: False)
        with patch(
            "module.runtime.process_manager.read_instance_supervisor_config",
            return_value=self.sample_cfg(handle_error=True),
        ):
            self.assertFalse(self.manager._should_auto_recover("run-1", dead))

    def test_non_recoverable_exit_results_and_single_tools_never_auto_recover(self):
        dead = SimpleNamespace(exitcode=0, is_alive=lambda: False)
        with patch(
            "module.runtime.process_manager.read_instance_supervisor_config",
            return_value=self.sample_cfg(handle_error=True),
        ):
            for result in (
                WorkerResult.FINISHED,
                WorkerResult.MANUAL_STOP,
                WorkerResult.UPDATE,
                WorkerResult.STOPPED_BY_POLICY,
            ):
                with self.subTest(result=result):
                    self.manager.exit_result = result
                    self.assertFalse(self.manager._should_auto_recover("run-1", dead))

            # 单次工具任务（如 DockScan）即使 ERROR 也不得自动重拉
            self.manager.exit_result = WorkerResult.ERROR
            self.manager.started_func = "DockScan"
            self.assertFalse(self.manager._should_auto_recover("run-1", dead))

    def test_handle_error_disabled_or_corrupt_config_blocks_recovery(self):
        dead = SimpleNamespace(exitcode=1, is_alive=lambda: False)
        self.manager.exit_result = WorkerResult.ERROR

        with patch(
            "module.runtime.process_manager.read_instance_supervisor_config",
            return_value=self.sample_cfg(handle_error=False),
        ):
            self.assertFalse(self.manager._should_auto_recover("run-1", dead))

        with patch(
            "module.runtime.process_manager.read_instance_supervisor_config",
            return_value=None,
        ):
            self.assertFalse(self.manager._should_auto_recover("run-1", dead))

    def test_hard_crash_triggers_backoff_and_restarts_clean_worker(self):
        self.manager.exit_result = None  # 未收到 ExitEvent 的硬崩溃 / OOM 强杀
        restarted = threading.Event()
        start_calls = []

        def fake_start(func, ev=None, **kwargs):
            start_calls.append((func, ev, kwargs))
            restarted.set()

        ev = threading.Event()
        self.manager._run_stop_event = ev

        with (
            patch(
                "module.runtime.process_manager.read_instance_supervisor_config",
                return_value=self.sample_cfg(handle_error=True, low_push_mode=False),
            ),
            patch.object(self.manager, "_force_kill_worker_for_recovery_locked", return_value=True),
            patch("module.runtime.process_manager.notify_supervisor_recovery") as notify,
            patch.object(self.manager, "start", side_effect=fake_start),
        ):
            self.assertTrue(
                self.manager.trigger_supervisor_recovery(
                    run_id="run-1",
                    reason="worker_crash",
                    force_kill_worker=False,
                    force_stop_emulator=False,
                )
            )
            self.assertTrue(restarted.wait(timeout=3))
            if self.manager._supervisor_thread:
                self.manager._supervisor_thread.join(timeout=2)

        self.assertEqual(len(start_calls), 1)
        self.assertEqual(start_calls[0][0], "alas")
        self.assertIs(start_calls[0][1], ev)
        self.assertTrue(start_calls[0][2]["_from_supervisor"])
        notify.assert_called_once()
        self.assertEqual(self.manager._supervisor_failure_count, 1)

    def test_stable_runtime_resets_supervisor_failure_count(self):
        self.manager._supervisor_failure_count = 4
        self.manager._run_started_at = time.monotonic() - (self.manager.SUPERVISOR_STABLE_RUNTIME + 10)
        restarted = threading.Event()

        with (
            patch(
                "module.runtime.process_manager.read_instance_supervisor_config",
                return_value=self.sample_cfg(handle_error=True, low_push_mode=True),
            ),
            patch.object(self.manager, "_force_kill_worker_for_recovery_locked", return_value=True),
            patch("module.runtime.process_manager.notify_supervisor_recovery"),
            patch.object(self.manager, "start", side_effect=lambda *a, **k: restarted.set()),
        ):
            self.manager.trigger_supervisor_recovery(run_id="run-1", reason="worker_crash")
            self.assertTrue(restarted.wait(timeout=3))
            if self.manager._supervisor_thread:
                self.manager._supervisor_thread.join(timeout=2)

        # 稳定运行超过阈值后应先清零，本次记为第 1 次失败
        self.assertEqual(self.manager._supervisor_failure_count, 1)

    def test_manual_stop_cancels_pending_supervisor_without_zombie_restart(self):
        self.manager.SUPERVISOR_BACKOFF_SCHEDULE = (30.0,)
        notified = threading.Event()
        start_mock = Mock()

        def notify_hook(*args, **kwargs):
            notified.set()
            return False

        with (
            patch(
                "module.runtime.process_manager.read_instance_supervisor_config",
                return_value=self.sample_cfg(handle_error=True),
            ),
            patch.object(self.manager, "_force_kill_worker_for_recovery_locked", return_value=True),
            patch("module.runtime.process_manager.notify_supervisor_recovery", side_effect=notify_hook),
            patch.object(self.manager, "start", start_mock),
            patch.object(self.manager, "_stop_worker_locked", return_value=(True, False)),
        ):
            self.assertTrue(self.manager.trigger_supervisor_recovery(run_id="run-1"))
            self.assertTrue(notified.wait(timeout=2))
            thread = self.manager._supervisor_thread
            # 退避期间用户点击停止，必须立刻打断且不得拉起新 worker
            self.assertTrue(self.manager.stop())
            if thread is not None:
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())

        start_mock.assert_not_called()

    def test_heartbeat_timeout_kills_active_freeze_but_ignores_idle_wait(self):
        cfg = self.sample_cfg(handle_error=True, heartbeat_timeout=10.0)
        with patch(
            "module.runtime.process_manager.read_instance_supervisor_config",
            return_value=cfg,
        ):
            # 1) IDLE_WAIT 即使长时间无新消息也绝不判定假死
            self.manager._consume_worker_message(
                HeartbeatEvent("run-1", WorkerHeartbeatMode.IDLE_WAIT, "wait_until"),
                "run-1",
            )
            # 后台日志不会覆盖 IDLE_WAIT 状态
            self.manager._consume_worker_message(Text("日报检查日志"), "run-1")
            self.manager._last_heartbeat_at = time.monotonic() - 999.0
            self.assertEqual(self.manager._heartbeat_mode, WorkerHeartbeatMode.IDLE_WAIT)
            self.assertFalse(self.manager._is_heartbeat_timed_out("run-1"))

            # 2) 切回 ACTIVE 后超过超时阈值立即判定假死
            self.manager._consume_worker_message(
                HeartbeatEvent("run-1", WorkerHeartbeatMode.ACTIVE, "loop"),
                "run-1",
            )
            self.manager._last_heartbeat_at = time.monotonic() - 15.0
            self.assertTrue(self.manager._is_heartbeat_timed_out("run-1"))

    def test_log_queue_handler_triggers_freeze_kill_and_emulator_force_stop(self):
        self.manager.HEARTBEAT_CHECK_INTERVAL = 0.0
        self.manager._last_heartbeat_at = time.monotonic() - 500.0
        self.manager._heartbeat_mode = WorkerHeartbeatMode.ACTIVE
        output = queue.Queue()
        fake_proc = Mock(pid=9999)
        fake_proc.is_alive.return_value = True

        with (
            patch(
                "module.runtime.process_manager.read_instance_supervisor_config",
                return_value=self.sample_cfg(handle_error=True, heartbeat_timeout=10.0),
            ),
            patch.object(self.manager, "trigger_supervisor_recovery", return_value=True) as recover,
        ):
            self.manager._thread_log_queue_handler(output, fake_proc, "run-1")

        recover.assert_called_once_with(
            run_id="run-1",
            reason="heartbeat_timeout",
            force_kill_worker=True,
            force_stop_emulator=True,
        )

    def test_low_push_mode_and_backoff_ladder(self):
        self.assertEqual(compute_backoff(1), 15.0)
        self.assertEqual(compute_backoff(2), 30.0)
        self.assertEqual(compute_backoff(3), 60.0)
        self.assertEqual(compute_backoff(4), 120.0)
        self.assertEqual(compute_backoff(9), 120.0)

        with patch("module.notify.handle_notify") as onepush, \
                patch("module.notify.notify_webui") as webui:
            self.assertFalse(
                notify_supervisor_recovery(
                    "alas",
                    self.sample_cfg(low_push_mode=True),
                    reason="worker_crash",
                    delay=15,
                    attempt=1,
                )
            )
            onepush.assert_not_called()
            webui.assert_not_called()

            self.assertTrue(
                notify_supervisor_recovery(
                    "alas",
                    self.sample_cfg(low_push_mode=False),
                    reason="heartbeat_timeout",
                    delay=30,
                    attempt=2,
                )
            )
            onepush.assert_called_once()
            webui.assert_called_once()


@unittest.skipUnless(IS_WINDOWS, "Windows MuMu12 精准硬杀测试")
class TestMumu12SingleInstanceHardKill(unittest.TestCase):
    @staticmethod
    def fake_proc(pid, name, cmdline=None):
        proc = Mock()
        proc.pid = pid
        proc.info = {"pid": pid, "name": name, "cmdline": cmdline or []}
        proc.name.return_value = name
        proc.is_running.return_value = False
        return proc

    def test_multi_open_info_mode_kills_only_target_and_spares_shared_gui_and_other_instances(self):
        # 实例 0 与实例 1 多开，共享 MuMuNxMain.exe (PID 100)，各自拥有独立 headless_pid
        info = {
            "0": {"is_process_started": True, "pid": 100, "headless_pid": 200},
            "1": {"is_process_started": True, "pid": 100, "headless_pid": 300},
        }
        procs = {
            100: self.fake_proc(100, "MuMuNxMain.exe"),
            200: self.fake_proc(200, "MuMuVMMHeadless.exe", ["--comment", "MuMuPlayer-12.0-0"]),
            300: self.fake_proc(300, "MuMuVMMHeadless.exe", ["--comment", "MuMuPlayer-12.0-1"]),
        }
        platform = PlatformWindows.__new__(PlatformWindows)
        platform.config = Mock()
        platform.emulator_instance = Mock(name="MuMuPlayer-12.0-1")
        platform.emulator_instance.name = "MuMuPlayer-12.0-1"

        with patch("psutil.Process", side_effect=lambda pid: procs[pid]):
            killed = platform._force_kill_mumu12_instance("F:/mumu/shell/MuMuPlayer.exe", 1, info=info)

        self.assertEqual(killed, 1)
        procs[300].kill.assert_called_once()
        procs[200].kill.assert_not_called()
        procs[100].kill.assert_not_called()

    def test_oom_info_timeout_falls_back_to_strict_cmdline_matching(self):
        # info 超时返回 None；命令行精确匹配实例 1，严禁误杀实例 10 / 0 / 共享服务
        p_target_vm = self.fake_proc(
            301, "MuMuVMMHeadless.exe", ["MuMuVMMHeadless.exe", "--comment", "MuMuPlayer-12.0-1", "--startvm", "abc"]
        )
        p_target_player = self.fake_proc(302, "MuMuPlayer.exe", ["MuMuPlayer.exe", "-v", "1"])
        p_inst_10 = self.fake_proc(
            401, "MuMuVMMHeadless.exe", ["MuMuVMMHeadless.exe", "--comment", "MuMuPlayer-12.0-10"]
        )
        p_inst_10_player = self.fake_proc(402, "MuMuPlayer.exe", ["MuMuPlayer.exe", "-v", "10"])
        p_inst_0 = self.fake_proc(
            201, "MuMuVMMHeadless.exe", ["MuMuVMMHeadless.exe", "--comment", "MuMuPlayer-12.0-0"]
        )
        p_shared_nx = self.fake_proc(100, "MuMuNxMain.exe", ["MuMuNxMain.exe", "-v", "1"])
        p_shared_svc = self.fake_proc(101, "MuMuVMMSVC.exe", ["MuMuVMMSVC.exe", "MuMuPlayer-12.0-1"])
        all_procs = [
            p_target_vm,
            p_target_player,
            p_inst_10,
            p_inst_10_player,
            p_inst_0,
            p_shared_nx,
            p_shared_svc,
        ]
        by_pid = {p.pid: p for p in all_procs}

        platform = PlatformWindows.__new__(PlatformWindows)
        platform.config = Mock()
        platform.emulator_instance = Mock()
        platform.emulator_instance.name = "MuMuPlayer-12.0-1"

        with (
            patch.object(PlatformWindows, "_query_mumu12_instances", return_value=None),
            patch("psutil.process_iter", return_value=all_procs),
            patch("psutil.Process", side_effect=lambda pid: by_pid[pid]),
        ):
            killed = platform._force_kill_mumu12_instance("F:/mumu/shell/MuMuPlayer.exe", 1)

        self.assertEqual(killed, 2)
        p_target_vm.kill.assert_called_once()
        p_target_player.kill.assert_called_once()
        p_inst_10.kill.assert_not_called()
        p_inst_10_player.kill.assert_not_called()
        p_inst_0.kill.assert_not_called()
        p_shared_nx.kill.assert_not_called()
        p_shared_svc.kill.assert_not_called()

    def test_mumu12_stop_timeout_invokes_single_instance_hard_kill(self):
        platform = PlatformWindows.__new__(PlatformWindows)
        platform.config = Mock()
        platform.execute = Mock(return_value=None)  # 模拟 shutdown_player 30s 超时
        platform._force_kill_mumu12_instance = Mock(return_value=1)

        instance = Mock()
        instance.__eq__ = lambda self, other: other == Emulator.MuMuPlayer12
        instance.emulator.path = "F:/mumu/shell/MuMuPlayer.exe"
        instance.MuMuPlayer12_id = 2
        instance.name = "MuMuPlayer-12.0-2"

        platform._emulator_stop(instance)

        platform._force_kill_mumu12_instance.assert_called_once_with(
            "F:/mumu/shell/MuMuPlayer.exe", 2
        )

    def test_mumu12_stop_already_stopped_return_codes_do_not_trigger_hard_kill(self):
        """实例本已关闭时 shutdown_player 返回 4294967294 / -2 不误触发硬杀。"""
        for code in (4294967294, -2):
            with self.subTest(returncode=code):
                platform = PlatformWindows.__new__(PlatformWindows)
                platform.config = Mock()
                platform.execute = Mock(return_value=SimpleNamespace(returncode=code))
                platform._mumu12_instances = Mock(
                    return_value={"6": {"is_process_started": False}}
                )
                platform._force_kill_mumu12_instance = Mock(return_value=0)

                instance = Mock()
                instance.__eq__ = lambda self, other: other == Emulator.MuMuPlayer12
                instance.emulator.path = "D:/MuMu Player 12/nx_main/MuMuNxMain.exe"
                instance.MuMuPlayer12_id = 6
                instance.name = "MuMuPlayer-12.0-6"

                platform._emulator_stop(instance)

                platform._force_kill_mumu12_instance.assert_not_called()

    def test_mumu12_stop_already_stopped_code_still_hard_kills_if_info_shows_running(self):
        """即便返回 4294967294，若 info 安全核验确认实例仍在运行，仍执行单实例硬杀兜底。"""
        platform = PlatformWindows.__new__(PlatformWindows)
        platform.config = Mock()
        platform.execute = Mock(return_value=SimpleNamespace(returncode=4294967294))
        info = {"6": {"is_process_started": True, "headless_pid": 999}}
        platform._mumu12_instances = Mock(return_value=info)
        platform._force_kill_mumu12_instance = Mock(return_value=1)

        instance = Mock()
        instance.__eq__ = lambda self, other: other == Emulator.MuMuPlayer12
        instance.emulator.path = "D:/MuMu Player 12/nx_main/MuMuNxMain.exe"
        instance.MuMuPlayer12_id = 6
        instance.name = "MuMuPlayer-12.0-6"

        platform._emulator_stop(instance)

        platform._force_kill_mumu12_instance.assert_called_once_with(
            "D:/MuMu Player 12/nx_main/MuMuNxMain.exe", 6, info=info
        )

    def test_mumu12_stop_other_nonzero_return_code_triggers_hard_kill(self):
        platform = PlatformWindows.__new__(PlatformWindows)
        platform.config = Mock()
        platform.execute = Mock(return_value=SimpleNamespace(returncode=1))
        platform._force_kill_mumu12_instance = Mock(return_value=1)

        instance = Mock()
        instance.__eq__ = lambda self, other: other == Emulator.MuMuPlayer12
        instance.emulator.path = "D:/MuMu Player 12/nx_main/MuMuNxMain.exe"
        instance.MuMuPlayer12_id = 6
        instance.name = "MuMuPlayer-12.0-6"

        platform._emulator_stop(instance)

        platform._force_kill_mumu12_instance.assert_called_once_with(
            "D:/MuMu Player 12/nx_main/MuMuNxMain.exe", 6
        )

    def test_cmdline_matches_android15_mumu_instances_with_strict_right_boundary(self):
        """单实例硬杀命令行兜底原生兼容 MuMuPlayer-15.0-* 且严守右边界防误伤多开。"""
        self.assertTrue(
            PlatformWindows._cmdline_matches_mumu12_index(
                ["MuMuVMMHeadless.exe", "--comment", "MuMuPlayer-15.0-2", "--startvm", "uuid"],
                2,
            )
        )
        self.assertTrue(
            PlatformWindows._cmdline_matches_mumu12_index(
                "MuMuVMMHeadless.exe --comment MuMuPlayerGlobal-15.0-1 --startvm uuid",
                1,
            )
        )
        # 实例 1 绝不可误匹配 10 / 15
        self.assertFalse(
            PlatformWindows._cmdline_matches_mumu12_index(
                ["MuMuVMMHeadless.exe", "--comment", "MuMuPlayer-15.0-10", "--startvm", "uuid"],
                1,
            )
        )
        self.assertFalse(
            PlatformWindows._cmdline_matches_mumu12_index(
                "MuMuVMMHeadless.exe --comment MuMuPlayer-15.0-15 --startvm uuid",
                1,
            )
        )

    def test_mumu12_wait_stopped_timeout_triggers_hard_kill_in_emulator_start(self):
        platform = PlatformWindows.__new__(PlatformWindows)
        platform.config = Mock(EmulatorInfo_Emulator="MuMuPlayer12")
        platform.emulator_instance = Mock()
        platform.emulator_instance.emulator.path = "F:/mumu/shell/MuMuPlayer.exe"
        platform.emulator_instance.MuMuPlayer12_id = 1
        platform._emulator_function_wrapper = Mock(return_value=True)
        platform._clean_mumu12_residue = Mock()
        platform._mumu12_wait_stopped = Mock(side_effect=[False, True])
        platform._force_kill_mumu12_instance = Mock(return_value=1)
        platform.emulator_start_watch = Mock(return_value=True)

        self.assertTrue(platform.emulator_start(deep=False))
        platform._force_kill_mumu12_instance.assert_called_once_with(
            "F:/mumu/shell/MuMuPlayer.exe", 1
        )
        self.assertEqual(platform._mumu12_wait_stopped.call_count, 2)


class TestMemoryPressureMonitor(unittest.TestCase):
    def make_manager(self, *, task=None, pending_event=False):
        manager = Mock()
        manager.config_name = "alas"
        manager.started_func = "alas"
        manager.alive = True
        manager.run_id = "run-m1"
        manager.current_task = task
        event = threading.Event()
        if pending_event:
            event.set()
        manager.request_memory_planned_restart.side_effect = lambda detail="": (event.set() or True)
        manager.has_pending_memory_restart.side_effect = event.is_set
        manager._event = event
        return manager

    @staticmethod
    def cfg(**overrides):
        base = {
            "handle_error": True,
            "memory_restart_enable": True,
            "emulator_memory_limit_mb": 4096.0,
            "system_memory_limit_percent": 90.0,
            "memory_over_limit_duration": 60.0,
            "emulator_type": "MuMuPlayer12",
            "emulator_name": "MuMuPlayer-12.0-0",
            "emulator_path": "F:/mumu/shell/MuMuPlayer.exe",
            "raw_data": {"OpsiCrossMonth": {"Scheduler": {"Sensitive": True}}},
        }
        base.update(overrides)
        return base

    def test_transient_spike_resets_without_triggering(self):
        monitor = MemoryPressureMonitor()
        manager = self.make_manager(task="Main")

        with (
            patch("module.runtime.supervisor.read_instance_supervisor_config", return_value=self.cfg()),
            patch.object(monitor, "measure_emulator_memory_mb", side_effect=[5000.0, 2000.0, 5000.0]),
            patch.object(monitor, "measure_system_memory_percent", return_value=50.0),
        ):
            self.assertEqual(monitor.check_instance(manager, now=100.0), "warning")
            self.assertEqual(monitor.check_instance(manager, now=130.0), "ok")
            # 再次超限时重新计时，不立即触发
            self.assertEqual(monitor.check_instance(manager, now=170.0), "warning")

        manager.request_memory_planned_restart.assert_not_called()

    def test_sensitive_task_defers_and_non_sensitive_triggers_planned_restart_then_escalates(self):
        monitor = MemoryPressureMonitor()
        manager = self.make_manager(task="OpsiCrossMonth")

        with (
            patch("module.runtime.supervisor.read_instance_supervisor_config", return_value=self.cfg()),
            patch.object(monitor, "measure_emulator_memory_mb", return_value=5000.0),
            patch.object(monitor, "measure_system_memory_percent", return_value=50.0),
        ):
            self.assertEqual(monitor.check_instance(manager, now=100.0), "warning")
            # 持续 65 秒但当前在跑敏感任务，延后
            self.assertEqual(monitor.check_instance(manager, now=165.0), "deferred_sensitive")
            manager.request_memory_planned_restart.assert_not_called()

            # 切换到非敏感任务后，立即走计划重启通道
            manager.current_task = "Main"
            self.assertEqual(monitor.check_instance(manager, now=170.0), "requested_planned_restart")
            manager.request_memory_planned_restart.assert_called_once()

            # 宽限期内继续等待
            self.assertEqual(monitor.check_instance(manager, now=200.0), "waiting_grace")
            manager.trigger_supervisor_recovery.assert_not_called()

            # 宽限期满仍未响应，升级为父进程强杀 + 单实例硬杀模拟器
            self.assertEqual(monitor.check_instance(manager, now=265.0), "escalated")
            manager.trigger_supervisor_recovery.assert_called_once_with(
                run_id="run-m1",
                reason="oom_restart",
                force_kill_worker=True,
                force_stop_emulator=True,
            )


class TestAlasResidualBlindspots(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("alas.logger"))
        self.enterContext(patch("alas.handle_notify"))
        self.enterContext(patch("alas.notify_webui"))
        self.addCleanup(worker_events.initialize, None, None)

    def make_script(self):
        script = AzurLaneAutoScript("test")
        script.__dict__["config"] = Mock(
            DailySummary_Enable=False,
            Backup_Enable=False,
            Error_HandleError=True,
            Error_StrictRestart=False,
            EmulatorManagement_MemoryRestartEnable=False,
            EmulatorManagement_ScheduledEmulatorRestart=False,
            EmulatorManagement_ForceScheduledRestart=False,
            task=Mock(command="Commission"),
        )
        script.config.cross_get.return_value = False
        return script

    def test_device_init_transient_transport_errors_become_recoverable(self):
        for exc in (
            AdbError("socket broken"),
            AdbTimeout("adb timeout"),
            ConnectionResetError("connection reset"),
            TimeoutError("timed out"),
            OSError("transient os error"),
        ):
            with self.subTest(exc=type(exc).__name__):
                script = self.make_script()
                with patch("module.device.device.Device", side_effect=exc):
                    with self.assertRaises(EmulatorNotRunningError) as caught:
                        _ = script.device
                self.assertIs(caught.exception.__cause__, exc)
                self.assertNotIn("device", script.__dict__)

    def test_device_init_transient_error_respects_handle_error_disabled_and_sensitive_task(self):
        script = self.make_script()
        script.config.Error_HandleError = False
        worker_events.initialize(Mock(), "r1")
        with patch("module.device.device.Device", side_effect=AdbTimeout("timeout")):
            with self.assertRaises(SystemExit) as caught:
                _ = script.device
        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(is_policy_stop())

        script2 = self.make_script()
        script2.config.Error_StrictRestart = True
        script2.config.cross_get.return_value = True
        worker_events.initialize(Mock(), "r2")
        with patch("module.device.device.Device", side_effect=ConnectionResetError("reset")):
            with self.assertRaises(SystemExit) as caught:
                _ = script2.device
        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(is_policy_stop())

    def test_config_hot_reload_retries_transient_io_errors_then_succeeds(self):
        script = AzurLaneAutoScript("test")
        script._config_loaded_once = True
        script.CONFIG_RELOAD_RETRY_DELAYS = (0, 0, 0)
        loaded_cfg = Mock()

        with (
            patch(
                "alas.AzurLaneConfig",
                side_effect=[PermissionError("locked"), json.JSONDecodeError("bad", "", 0), loaded_cfg],
            ) as loader,
            patch("alas.time.sleep") as sleep_mock,
        ):
            cfg = script.config

        self.assertIs(cfg, loaded_cfg)
        self.assertEqual(loader.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_config_hot_reload_persistent_failure_marks_policy_stop(self):
        script = AzurLaneAutoScript("test")
        script._config_loaded_once = True
        script.CONFIG_RELOAD_RETRY_DELAYS = (0, 0)
        worker_events.initialize(Mock(), "r-cfg")

        with (
            patch("alas.AzurLaneConfig", side_effect=OSError("disk error")),
            patch("alas.time.sleep"),
        ):
            with self.assertRaises(SystemExit) as caught:
                _ = script.config

        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(is_policy_stop())

    def test_emulator_op_busy_persisting_beyond_timeout_exits_recoverably_for_supervisor(self):
        script = self.make_script()
        worker_events.initialize(Mock(), "r-lock")
        # 首次忙碌不退出
        script._handle_emulator_op_busy("模拟器重启", EmulatorOpBusy("busy"))
        # 模拟连续忙碌已超过 RESTART_EMULATOR_OP_TIMEOUT
        script._emulator_op_busy_since = time.monotonic() - (RESTART_EMULATOR_OP_TIMEOUT + 5)

        with self.assertRaises(SystemExit) as caught:
            script._handle_emulator_op_busy("模拟器重启", EmulatorOpBusy("busy"))

        self.assertEqual(caught.exception.code, 1)
        # Error_HandleError=True 时必须不打策略停机标记，让父进程监督清理并重启
        self.assertFalse(is_policy_stop())

    def test_emulator_op_busy_deadlock_marks_policy_stop_when_handle_error_disabled(self):
        script = self.make_script()
        script.config.Error_HandleError = False
        worker_events.initialize(Mock(), "r-lock-off")
        script._handle_emulator_op_busy("模拟器重启", EmulatorOpBusy("busy"))
        script._emulator_op_busy_since = time.monotonic() - (RESTART_EMULATOR_OP_TIMEOUT + 5)

        with self.assertRaises(SystemExit) as caught:
            script._handle_emulator_op_busy("模拟器重启", EmulatorOpBusy("busy"))

        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(is_policy_stop())

    def test_device_io_with_timeout_turns_hung_app_stop_into_emulator_not_running(self):
        script = self.make_script()
        gate = threading.Event()
        self.addCleanup(gate.set)

        with self.assertRaises(EmulatorNotRunningError):
            script._device_io_with_timeout(lambda: gate.wait(5), timeout=0.05, operation_name="等待前关闭游戏")

    def test_server_checker_wait_until_available_emits_idle_wait_and_restores_active(self):
        out = queue.Queue()
        worker_events.initialize(out.put, "r-sc")
        checker = ServerChecker.__new__(ServerChecker)
        checker._timer = Mock()
        checker._timer.limit = 0
        states = [False, True]
        checker.is_available = Mock(side_effect=lambda: states.pop(0))
        checker.check_now = Mock()

        checker.wait_until_available()

        events = []
        while not out.empty():
            events.append(out.get_nowait())
        self.assertEqual(
            events,
            [
                HeartbeatEvent("r-sc", WorkerHeartbeatMode.IDLE_WAIT, "server_checker"),
                HeartbeatEvent("r-sc", WorkerHeartbeatMode.ACTIVE, "server_checker_done"),
            ],
        )

    def test_wait_until_emits_idle_wait_and_restores_active(self):
        out = queue.Queue()
        worker_events.initialize(out.put, "r-wu")
        script = self.make_script()
        script.config.should_reload.return_value = True
        now = datetime(2026, 12, 12, 12, 0, 0)

        with patch("alas.current_time", return_value=now), patch("alas.time.sleep"):
            self.assertFalse(script.wait_until(now + timedelta(minutes=10)))

        events = []
        while not out.empty():
            events.append(out.get_nowait())
        self.assertEqual(events[0], HeartbeatEvent("r-wu", WorkerHeartbeatMode.IDLE_WAIT, "wait_until"))
        self.assertEqual(events[-1], HeartbeatEvent("r-wu", WorkerHeartbeatMode.ACTIVE, "wait_until_done"))

    def test_memory_restart_event_consumed_in_loop_via_planned_restart(self):
        script = self.make_script()
        script.is_first_task = False
        script._channel_float_done = True
        script.__dict__["device"] = Mock()
        script.__dict__["checker"] = Mock()
        script.checker.is_recovered.return_value = False
        script.checker.is_available.return_value = True
        script._start_watchdog = Mock()
        script._stop_daily_summary_scheduler = Mock()
        script._try_restart_emulator = Mock(return_value=True)
        script.stop_event = Mock()
        script.stop_event.is_set.side_effect = [False, True]
        mem_ev = threading.Event()
        mem_ev.set()
        script.memory_restart_event = mem_ev

        with (
            patch("module.config.utils.is_oobe_needed", return_value=False),
            patch("module.base.backup.backup"),
            patch("alas.del_cached_property"),
            patch.object(AzurLaneAutoScript, "_log_source_watermark"),
        ):
            script.loop()

        self.assertFalse(mem_ev.is_set())
        script._try_restart_emulator.assert_called_once_with(planned=True)
        script.config.task_call.assert_called_once_with("Restart")


if __name__ == "__main__":
    unittest.main()
