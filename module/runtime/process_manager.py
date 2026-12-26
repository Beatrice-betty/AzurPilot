"""实例进程管理器。

管理 Alas 多实例运行时的进程生命周期，包括进程池维护、状态追踪
（运行中/停止/异常）及进程间通信的安全处理逻辑。
"""
import argparse
import os
import queue
import threading
import time
import uuid
from collections.abc import Sequence
from multiprocessing import Process
from typing import Dict, List, Union

import inflection
from rich.console import ConsoleRenderable
from rich.text import Text

from module.base.runtime_params import (
    SUPERVISOR_BACKOFF_SCHEDULE,
    SUPERVISOR_EMULATOR_STOP_TIMEOUT,
    SUPERVISOR_STABLE_RUNTIME,
)
from module.config.utils import DEFAULT_CONFIG_NAME
from module.island.walk import IslandWalkRequest
from module.logger import logger, set_console_logger, set_file_logger, set_func_logger
from module.runtime.process_control import is_process_alive, stop_process, stop_process_tree
from module.runtime.setting import State
from module.runtime.supervisor import (
    compute_backoff,
    memory_monitor,
    notify_supervisor_recovery,
    read_instance_supervisor_config,
    run_emulator_force_stop,
)
from module.runtime.worker_events import (
    ExitEvent,
    HeartbeatEvent,
    TaskEvent,
    WorkerHeartbeatMode,
    WorkerResult,
    is_policy_stop,
)
from module.runtime.worker_registry import (
    get_workers,
    is_current_owner,
    process_matches,
    register_worker,
    unregister_worker,
)
from module.submodule.submodule import load_mod
from module.submodule.utils import (
    get_available_func,
    get_available_mod,
    get_available_mod_func,
    get_config_mod,
    get_func_mod,
    list_mod_instance,
)

_STOP_ACTION_UNSET = object()


def memory_governs(instance: str) -> bool:
    """该实例是否由「记忆运行」接管。

    读取失败时按未开启处理，保持原有的缓存清单恢复行为。
    """
    try:
        from module.runtime.startup_memory import get_startup_remember
        return get_startup_remember(instance)
    except Exception:
        logger.warning(f'[WebUI-进程管理] 读取 [{instance}] 的记忆运行开关失败，按缓存清单恢复')
        return False


def prepare_statistics(config_directory=None) -> bool:
    """尝试准备普通总库；数据库不可用时记录告警并降级，不阻断主进程启动。"""
    import sqlite3
    from module.persistence.database import initialize
    from module.persistence.migration import MigrationError
    try:
        initialize(config_directory)
        return True
    except (OSError, sqlite3.Error, ValueError, MigrationError) as exc:
        logger.warning(
            '[存储] 普通业务数据库暂不可用，主进程将继续启动（统计与数据库持久化将降级）：%s: %s',
            type(exc).__name__,
            exc,
        )
        return False


class ProcessManager:
    """单个 Alas 配置实例的进程生命周期管理器。

    管理工作进程启动、优雅与强制停止、日志及截图队列消费，维护多实例间的进程隔离。

    Attributes:
        config_name: 配置实例名称。
        current_task: 当前正在执行的任务名称。
        started_func: 启动时指定的目标函数或模块。
        run_id: 当前运行轮次的唯一标识 UUID。
        exit_result: 退出结果状态枚举。
        renderables: 缓存的日志渲染元素列表。
        renderables_max_length: 日志条目上限。
        renderables_reduce_length: 超出上限时单次削减条数。
        thd_log_queue_handler: 日志队列处理线程。
    """
    _processes: Dict[str, "ProcessManager"] = {}
    _managers_lock = threading.RLock()
    _preview_demand_registered = False
    _lifecycle_locks: Dict[str, threading.RLock] = {}
    _lifecycle_locks_lock = threading.Lock()
    MANUAL_STOP_ACTION_TIMEOUT = 30
    SUPERVISOR_BACKOFF_SCHEDULE = SUPERVISOR_BACKOFF_SCHEDULE
    SUPERVISOR_STABLE_RUNTIME = SUPERVISOR_STABLE_RUNTIME
    SUPERVISOR_EMULATOR_STOP_TIMEOUT = SUPERVISOR_EMULATOR_STOP_TIMEOUT
    HEARTBEAT_CHECK_INTERVAL = 5.0
    SUPERVISOR_CONFIG_CACHE_TTL = 15.0

    def __init__(self, config_name: str = DEFAULT_CONFIG_NAME) -> None:
        """初始化实例进程管理器。

        Args:
            config_name: 配置实例名称。
        """
        self.config_name = config_name
        self._renderable_queue: queue.Queue[
            ConsoleRenderable | TaskEvent | HeartbeatEvent | ExitEvent
        ] = State.manager.Queue()
        self._preview_queue = None
        self._preview_enabled_event = None
        self.current_task = None
        self.started_func = None
        self.run_id = None
        self.exit_result: WorkerResult | None = None
        self._worker_observed = False
        self._runtime_lock = threading.RLock()
        self._queue_lock = threading.Lock()
        self.renderables: List[ConsoleRenderable] = []
        self.renderables_max_length = 400
        self.renderables_reduce_length = 80
        self._process: Process | None = None
        self.thd_log_queue_handler: threading.Thread | None = None
        self._state_override: int | None = None
        self._state_override_deadline: float | None = None
        # 父进程监督与心跳状态
        self._last_heartbeat_at: float = 0.0
        self._heartbeat_mode: WorkerHeartbeatMode = WorkerHeartbeatMode.ACTIVE
        self._heartbeat_detail: str | None = None
        self._run_started_at: float | None = None
        self._run_stop_event: threading.Event | None = None
        self._memory_restart_event = None
        self._manual_stop_requested: bool = False
        self._supervisor_cancel: threading.Event = threading.Event()
        self._supervisor_generation: int = 0
        self._supervisor_failure_count: int = 0
        self._supervisor_thread: threading.Thread | None = None
        self._supervisor_enabled: bool = True
        self._supervisor_config_cache: tuple[float, dict | None] | None = None

    @classmethod
    def _get_lifecycle_lock(cls, config_name: str) -> threading.RLock:
        """获取指定配置实例共享的生命周期互斥锁。

        Args:
            config_name: 实例名称。

        Returns:
            threading.RLock: 对应的可重入锁对象。
        """
        with cls._lifecycle_locks_lock:
            try:
                return cls._lifecycle_locks[config_name]
            except KeyError:
                lock = threading.RLock()
                cls._lifecycle_locks[config_name] = lock
                return lock

    def set_state_override(self, state: int, duration: float = 10) -> None:
        """强制设置临时的 UI 状态，用于图标与状态展示测试。

        Args:
            state: 状态值（1=运行中, 2=停止, 3=错误, 4=更新）。
            duration: 覆盖持续时间（秒），为 0 或 None 时持续生效直到手动清除。

        Raises:
            ValueError: 传入无效的状态码。
        """
        if state not in (1, 2, 3, 4):
            raise ValueError(f"Invalid state override: {state}")
        self._state_override = state
        if duration and duration > 0:
            self._state_override_deadline = time.time() + duration
        else:
            self._state_override_deadline = None

    def clear_state_override(self) -> None:
        """清除手动设置的临时状态覆盖。"""
        self._state_override = None
        self._state_override_deadline = None

    def _get_state_override(self) -> int | None:
        """获取当前有效的临时状态覆盖值（若已过期则自动清除）。

        Returns:
            int | None: 状态码；无覆盖或已过期返回 None。
        """
        if self._state_override is None:
            return None
        if (
            self._state_override_deadline is not None
            and time.time() >= self._state_override_deadline
        ):
            self.clear_state_override()
            return None
        return self._state_override

    def start(
        self,
        func: str | IslandWalkRequest | None,
        ev: threading.Event | None = None,
        *,
        _from_supervisor: bool = False,
        _expected_generation: int | None = None,
    ) -> None:
        """启动实例子进程运行指定任务或调度器。

        Args:
            func: 执行的功能或模块名称；为 None 时自动从配置获取。
            ev: 可选的通知子进程退出的同步事件对象。
            _from_supervisor: 内部标记，表示由父进程监督自动恢复发起。
            _expected_generation: 监督恢复期望的生命周期代数，防止与手动停止竞态。
        """
        # 更新事务持有 restart_lock；清理过程持有 cleanup_lock。请求线程不能在事务
        # 期间长期阻塞；同线程的 RLock 重入仍允许更新失败后的实例恢复。
        if not State.restart_lock.acquire(blocking=False):
            logger.info(f"[{self.config_name}] WebUI 更新或重启事务进行中，拒绝启动 worker")
            return
        try:
            if not State.cleanup_lock.acquire(blocking=False):
                logger.info(f"[{self.config_name}] WebUI 清理进行中，拒绝启动 worker")
                return
            try:
                from module.runtime.account_vault import OPERATIONS
                with self._get_lifecycle_lock(self.config_name), OPERATIONS:
                    if State._restart_requested or State._clearup:
                        logger.warning(
                            f"[{self.config_name}] WebUI 正在重启或已清理，拒绝启动 worker"
                        )
                        return
                    if _from_supervisor:
                        with self._runtime_lock:
                            if self._manual_stop_requested or (
                                _expected_generation is not None
                                and self._supervisor_generation != _expected_generation
                            ):
                                logger.info(
                                    f"[{self.config_name}] 监督恢复已被手动操作或新轮次取消，放弃重启"
                                )
                                return
                    if self.alive:
                        return
                    # alive 在登记不可验证时保守返回 False；
                    # 此处再次确认登记状态，防止在登记不一致时启动重复 worker。
                    _pid, _, _verified = self._registered_worker()
                    if not _verified:
                        logger.warning(
                            f"[{self.config_name}] Worker 登记不一致，拒绝启动以避免重复"
                        )
                        return
                    if func is None:
                        func = get_config_mod(self.config_name)
                    prepare_statistics()
                    from module.api.account_service import prepare_worker
                    account_key = prepare_worker(self.config_name)
                    self.started_func = 'IslandWalkPlayback' if isinstance(func, IslandWalkRequest) else func
                    now = time.monotonic()
                    with self._runtime_lock:
                        if not _from_supervisor:
                            self._supervisor_failure_count = 0
                            self._manual_stop_requested = False
                        self._supervisor_cancel.set()
                        self._supervisor_cancel = threading.Event()
                        self._supervisor_generation += 1
                        self._supervisor_config_cache = None
                        self.current_task = None
                        self.run_id = uuid.uuid4().hex
                        self.exit_result = None
                        self._run_started_at = now
                        self._last_heartbeat_at = now
                        self._heartbeat_mode = WorkerHeartbeatMode.ACTIVE
                        self._heartbeat_detail = "starting"
                        self._run_stop_event = ev
                        # 每轮独立队列，旧读线程不会消费新 worker 的事件。
                        self._renderable_queue = State.manager.Queue()
                        self._queue_lock = threading.Lock()
                    memory_monitor.reset_instance(self.config_name)
                    self._ensure_preview_demand_hook()
                    self._preview_queue = State.manager.Queue(maxsize=2)
                    self._preview_enabled_event = (
                        State.manager.Event()
                        if hasattr(State.manager, "Event")
                        else None
                    )
                    self._memory_restart_event = (
                        State.manager.Event()
                        if self.started_func == "alas" and hasattr(State.manager, "Event")
                        else None
                    )
                    from module.runtime.preview import hub
                    from module.persistence.database import current_directory
                    if self._preview_enabled_event is not None and hub.has_watchers(self.config_name):
                        self._set_preview_enabled(True)
                    if hub.has_watchers(self.config_name):
                        hub.publish(self.config_name, {"instance": self.config_name, "image": None, "capturedAt": None})
                    else:
                        hub.discard(self.config_name)
                    args = (
                        self.config_name,
                        func,
                        self._renderable_queue,
                        ev,
                        self._preview_queue,
                        self.run_id,
                        account_key,
                        str(current_directory()),
                        self._memory_restart_event,
                        self._preview_enabled_event,
                    )
                    process = Process(
                        target=ProcessManager.run_process,
                        args=args,
                    )
                    self._process = process
                    try:
                        process.start()
                        self._register_process(process.pid)
                    except Exception:
                        self._terminate_unregistered_process(process)
                        # 回滚失败时仍保留可信句柄，alive 会阻止重复启动。
                        if not self._is_process_alive(process):
                            self._process = None
                        self.exit_result = WorkerResult.ERROR
                        raise
                    self.start_log_queue_handler()
            finally:
                State.cleanup_lock.release()
        finally:
            State.restart_lock.release()

    def start_log_queue_handler(self) -> None:
        """启动后台线程监听并分发工作进程的日志和截图队列。"""
        threading.Thread(target=self._thread_preview_queue_handler,
                         args=(self._preview_queue, self.run_id), daemon=True).start()
        self.thd_log_queue_handler = threading.Thread(
            target=self._thread_log_queue_handler,
            args=(self._renderable_queue, self._process, self.run_id, self._queue_lock),
        )
        self.thd_log_queue_handler.start()

    def cancel_supervisor(self, *, manual_stop: bool = False) -> None:
        """立即取消待执行的父进程监督恢复任务，避免与手动停止/更新/清理竞态。"""
        with self._runtime_lock:
            if manual_stop:
                self._manual_stop_requested = True
                self._supervisor_failure_count = 0
            self._supervisor_cancel.set()
            self._supervisor_generation += 1
        memory_monitor.reset_instance(self.config_name)

    @classmethod
    def cancel_all_supervisors(cls) -> None:
        """取消全部实例的父进程监督恢复定时器（WebUI 清理/重启前调用）。"""
        with cls._managers_lock:
            managers = list(cls._processes.values())
        for manager in managers:
            manager.cancel_supervisor()

    def request_memory_planned_restart(self, detail: str = "") -> bool:
        """向运行中的 worker 发送计划内存重启信号（不计业务报错）。"""
        event = self._memory_restart_event
        if event is None:
            return False
        try:
            event.set()
        except (OSError, EOFError, BrokenPipeError):
            return False
        if detail:
            self._append_renderable(
                Text(f"[{self.config_name}] [内存预警] {detail}，已通知调度器按计划重启模拟器\n")
            )
        return True

    def has_pending_memory_restart(self) -> bool:
        """查询计划内存重启信号是否仍未被 worker 消费。"""
        event = self._memory_restart_event
        if event is None:
            return False
        try:
            return bool(event.is_set())
        except (OSError, EOFError, BrokenPipeError):
            return False

    def stop(self) -> bool:
        """停止 worker 进程树，并返回是否确认全部结束。

        Returns:
            bool: 进程树全部退出并成功注销登记返回 True，否则返回 False。
        """
        self.cancel_supervisor(manual_stop=True)
        with self._get_lifecycle_lock(self.config_name):
            stopped, should_run_action = self._stop_worker_locked()
        if stopped and should_run_action:
            from module.runtime.supervisor import restore_emulator_window_if_needed

            restore_emulator_window_if_needed(self.config_name)
        if stopped:
            logger.info(f"[{self.config_name}] 已退出")
        else:
            logger.warning(f"[{self.config_name}] worker 未完全停止")
        return stopped

    def stop_by_user(self, action: object = _STOP_ACTION_UNSET) -> bool:
        """停止 worker 后执行用户配置的收尾动作。

        该入口仅供 WebUI 的停止按钮使用。更新、WebUI 清理和 MCP 仍调用
        ``stop()``，从而避免非用户停止意外关闭游戏或模拟器。

        ``stay_there`` 直接复用最初的强制停止路径，不启动收尾进程，确保
        停止行为和响应速度与未引入停止后动作前完全一致。未传入动作时保留
        旧调用行为，由独立收尾进程重新读取配置。

        Args:
            action: 可选的停止收尾动作（如 'stay_there', 'close_game' 等）。

        Returns:
            bool: 进程已停止且收尾逻辑执行完成返回 True。
        """
        if action is not _STOP_ACTION_UNSET:
            from module.runtime.scheduler_stop import normalize_stop_action

            if normalize_stop_action(action) == "stay_there":
                return self.stop()

        self.cancel_supervisor(manual_stop=True)
        with self._get_lifecycle_lock(self.config_name):
            stopped, should_run_action = self._stop_worker_locked()
            if stopped and should_run_action:
                self._run_manual_stop_action_locked()

        if stopped:
            logger.info(f"[{self.config_name}] 已退出")
        else:
            logger.warning(f"[{self.config_name}] worker 未完全停止")
        return stopped

    def _stop_worker_locked(self) -> tuple[bool, bool]:
        """在实例生命周期锁内终止 worker，并返回是否可执行收尾动作。

        Returns:
            tuple[bool, bool]: (进程是否已完全停止, 是否允许触发收尾动作)。
        """
        self.cancel_supervisor(manual_stop=True)
        process = self._process
        local_process_alive = self._is_process_alive(process)

        if local_process_alive:
            pid, record, pid_verified = self._registered_worker(process.pid)
        else:
            pid, record, pid_verified = self._registered_worker()

        # 只有验证过的登记 worker 或当前存活的本地句柄才允许触发后续动作，
        # 避免清理失效登记时关闭了无关实例的游戏或模拟器。
        should_run_action = (pid is not None and pid_verified) or local_process_alive

        # _registered_worker 可能已通过 join(0) 回收僵尸句柄，
        # 或 worker 在此期间自然退出。同步本地活性状态，
        # 避免因过时的 local_process_alive 误判 stop 失败。
        if local_process_alive and not self._is_process_alive(self._process):
            local_process_alive = False

        stopped = pid is None and not local_process_alive
        if not pid_verified:
            logger.error(f"[{self.config_name}] worker 身份无法确认，保留登记并拒绝终止")
            stopped = False
        elif pid is not None:
            stopped = stop_process_tree(
                process if local_process_alive else None,
                record=record,
                name=f"worker {self.config_name}",
                timeout=5 if local_process_alive else 0,
            )
        if stopped:
            self._process = None
            stopped = self._unregister_process()
            if stopped and pid is not None:
                with self._runtime_lock:
                    self.exit_result = WorkerResult.MANUAL_STOP
                    self.current_task = None
                self._append_renderable(Text(f"[{self.config_name}] exited. Reason: Manual stop\n"))
        if not stopped:
            logger.error(f"[{self.config_name}] 停止工作进程失败 PID {pid}")
        log_queue_handler = self.thd_log_queue_handler
        if log_queue_handler is not None:
            log_queue_handler.join(timeout=1)
            if log_queue_handler.is_alive():
                logger.warning(
                    "[WebUI-进程管理] 日志队列处理线程未在 1 秒内停止"
                )

        return stopped, should_run_action

    def _run_manual_stop_action_locked(self) -> None:
        """在 worker 退出后运行独立收尾进程，并限制其最长运行时间。"""
        process = Process(
            target=ProcessManager.run_manual_stop_action,
            args=(self.config_name,),
        )
        try:
            process.start()
        except Exception:
            logger.exception(f"[{self.config_name}] 启动停止收尾进程失败")
            return

        process.join(timeout=self.MANUAL_STOP_ACTION_TIMEOUT)
        try:
            alive = process.is_alive()
        except (OSError, ValueError, AssertionError):
            alive = False
        if alive:
            logger.warning(
                f"[{self.config_name}] 停止收尾动作超过 "
                f"{self.MANUAL_STOP_ACTION_TIMEOUT} 秒，正在终止"
            )
            self._terminate_manual_stop_action(process)
            return

        exitcode = getattr(process, "exitcode", None)
        if exitcode not in (None, 0):
            logger.warning(f"[{self.config_name}] 停止收尾进程异常退出: {exitcode}")

    @staticmethod
    def _terminate_manual_stop_action(process: Process) -> None:
        """终止超时收尾进程及其子树，避免遗留设备操作。

        Args:
            process: 收尾子进程对象。
        """
        if not stop_process_tree(process, name="停止收尾", timeout=1, kill_timeout=1):
            logger.warning("[WebUI-进程管理] 终止停止收尾进程失败")

    @staticmethod
    def run_manual_stop_action(config_name: str) -> None:
        """独立进程入口，延迟导入以避免 WebUI 父进程加载设备依赖。

        Args:
            config_name: 配置实例名称。
        """
        from module.runtime.scheduler_stop import run_stop_action

        run_stop_action(config_name)

    _is_process_alive = staticmethod(is_process_alive)

    @classmethod
    def _terminate_unregistered_process(cls, process: Process) -> None:
        """通过本地句柄回滚登记失败的进程及其子树。

        Args:
            process: 启动异常的未登记子进程句柄。
        """
        if not stop_process_tree(process, name="未登记 worker", timeout=3):
            logger.warning("[WebUI-进程管理] 回滚未登记 worker 失败")
            # 树枚举可能被拒绝，但刚创建的 Process 句柄仍可安全终止根进程。
            stop_process(process, timeout=3)

    def _registered_worker(
        self, expected_pid: int | None = None
    ) -> tuple[int | None, dict | None, bool]:
        """返回已验证的 worker 身份；调用方必须持有生命周期锁。

        Args:
            expected_pid: 预期的进程 PID。

        Returns:
            tuple[int | None, dict | None, bool]: (进程 PID, 登记记录字典, 是否通过验证)。
        """
        registry = State.process_registry
        cached_pid = None
        if registry is not None:
            try:
                cached_pid = registry.get(self.config_name)
                cached_pid = int(cached_pid) if cached_pid is not None else None
            except Exception as exc:
                logger.warning(f"[{self.config_name}] 无法读取 worker PID 缓存: {exc}")
        try:
            expected_pid = int(expected_pid) if expected_pid is not None else None
        except (TypeError, ValueError):
            return None, None, False

        pid = expected_pid if expected_pid is not None else cached_pid
        try:
            record = get_workers(os.getpid()).get(self.config_name)
            if record is None:
                # 缓存只用于兼容；缺少身份的缓存 PID 不能授权终止或重复启动。
                return pid, None, pid is None
            record_pid = int(record["pid"])
            if expected_pid is not None and expected_pid != record_pid:
                logger.error(f"[{self.config_name}] 本地 worker 与持久化身份不一致")
                return expected_pid, None, False
            pid = record_pid
            if not is_current_owner(os.getpid()):
                logger.error(f"[{self.config_name}] 当前 WebUI 不拥有 worker 登记")
                return pid, None, False
            matches = process_matches(record)
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            logger.error(f"[{self.config_name}] 无法验证 worker PID {pid}: {exc}")
            return pid, None, False

        if matches is True:
            if registry is not None and cached_pid != pid:
                try:
                    registry[self.config_name] = pid
                except Exception as exc:
                    logger.warning(f"[{self.config_name}] 无法修复 worker PID 缓存: {exc}")
            return pid, record, True

        if matches is False:
            logger.error(
                f"[{self.config_name}] worker PID {pid} 已复用，清除过期登记但不终止该进程"
            )
        else:
            logger.info(f"[{self.config_name}] worker PID {pid} 已退出，清除过期登记")

        unregistered = self._unregister_process()
        if expected_pid is not None:
            # process_matches 已确认进程死亡（返回 None）或 PID 已复用
            # （返回 False），本地句柄可能是未 join 的僵尸。
            # 尝试 join 回收僵尸句柄，避免将已死进程误报为存活。
            try:
                process = self._process
                if process is not None and process.pid == expected_pid:
                    process.join(timeout=0)
            except (OSError, ValueError, AssertionError):
                pass
            # join 后若句柄不再报告存活，说明已是僵尸，已回收。
            if not self._is_process_alive(self._process):
                self._process = None
                if unregistered:
                    return None, None, True
            return expected_pid, None, False
        if unregistered:
            return None, None, True
        return pid, None, False

    def _registered_pid(self) -> tuple[int | None, bool]:
        """返回登记的 worker PID 及其身份是否已被持久化记录确认。

        Returns:
            tuple[int | None, bool]: (PID, 是否已验证)。
        """
        pid, _, verified = self._registered_worker()
        return pid, verified

    def _register_process(self, pid: int | None) -> None:
        """登记启动的工作进程 PID。

        Args:
            pid: 进程 PID。
        """
        if pid is None:
            return
        register_worker(os.getpid(), self.config_name, pid)
        if State.process_registry is not None:
            State.process_registry[self.config_name] = pid

    def _unregister_process(self) -> bool:
        """从注册表中注销当前实例的工作进程记录。

        Returns:
            bool: 注销成功返回 True，当前 WebUI 不拥有所有权或出错返回 False。
        """
        try:
            if not unregister_worker(os.getpid(), self.config_name):
                logger.error(
                    f"[{self.config_name}] 当前 WebUI 不拥有 worker 登记，拒绝清除"
                )
                return False
        except Exception as exc:
            logger.exception_context(
                title='无法清除 worker 登记',
                exc=exc,
                impact='父进程会在下一次重启前再次验证该 PID。',
                action='检查 config 目录写入权限。',
                level=40,
            )
            return False
        if State.process_registry is not None:
            State.process_registry.pop(self.config_name, None)
        return True

    @classmethod
    def _ensure_preview_demand_hook(cls) -> None:
        """在全局 PreviewHub 上注册一次按需编码回调，将观看需求同步给各实例 worker。"""
        if cls._preview_demand_registered:
            return
        from module.runtime.preview import hub
        with cls._managers_lock:
            if cls._preview_demand_registered:
                return
            hub.subscribe_demand(cls._on_preview_demand_changed)
            cls._preview_demand_registered = True

    @classmethod
    def _on_preview_demand_changed(cls, instance: str, active: bool) -> None:
        with cls._managers_lock:
            manager = cls._processes.get(instance)
        if manager is not None:
            manager._set_preview_enabled(active)

    def _set_preview_enabled(self, active: bool) -> None:
        """同步指定实例子进程的预览编码开关，托盘或无人观看时关闭以节省内存。"""
        event = self._preview_enabled_event
        if event is None:
            return
        try:
            if active:
                event.set()
            else:
                event.clear()
        except (OSError, EOFError, BrokenPipeError):
            pass

    def _thread_preview_queue_handler(self, output, run_id):
        """从子进程接收已编码截图并通知浏览器，不访问设备。

        Args:
            output: 截图帧队列。
            run_id: 运行轮次 ID。
        """
        from module.runtime.preview import hub
        try:
            while self.run_id == run_id:
                try:
                    frame = output.get(timeout=0.5)
                    with self._get_lifecycle_lock(self.config_name):
                        if frame.pop('runId', None) == self.run_id and hub.has_watchers(self.config_name):
                            hub.publish(self.config_name, frame)
                except queue.Empty:
                    if not self.alive:
                        return
                except (EOFError, OSError):
                    return
        finally:
            if self.run_id == run_id:
                hub.discard(self.config_name)

    def _consume_worker_message(self, message, run_id) -> None:
        """解析并消费子进程发送的事件消息。

        状态只接受当前轮事件；已确认的最终结果不被迟到事件覆盖。

        Args:
            message: 事件或日志消息对象。
            run_id: 运行轮次 ID。
        """
        now = time.monotonic()
        with self._runtime_lock:
            if run_id != self.run_id:
                return
            if isinstance(message, HeartbeatEvent):
                if message.run_id != self.run_id or self.exit_result is not None:
                    return
                self._last_heartbeat_at = now
                self._heartbeat_mode = message.mode
                self._heartbeat_detail = message.detail
                return
            if isinstance(message, (TaskEvent, ExitEvent)):
                if message.run_id != self.run_id:
                    return
                if self.exit_result is not None:
                    return
                if isinstance(message, TaskEvent):
                    self.current_task = message.command
                    self._last_heartbeat_at = now
                    if message.command is not None:
                        self._heartbeat_mode = WorkerHeartbeatMode.ACTIVE
                else:
                    self.exit_result = message.result
                    self.current_task = None
                return
            # 普通日志输出也说明 worker 仍在存活，但不得覆盖合法的 IDLE_WAIT 阶段。
            self._last_heartbeat_at = now
        self._append_renderable(message)

    def _get_cached_supervisor_config(self) -> dict | None:
        """短缓存读取实例配置，避免队列循环高频磁盘 I/O。"""
        now = time.monotonic()
        with self._runtime_lock:
            cached = self._supervisor_config_cache
            if cached is not None and (now - cached[0]) < self.SUPERVISOR_CONFIG_CACHE_TTL:
                return cached[1]
        cfg = read_instance_supervisor_config(self.config_name)
        with self._runtime_lock:
            self._supervisor_config_cache = (now, cfg)
        return cfg

    def _is_heartbeat_timed_out(self, run_id: str) -> bool:
        """检查当前活跃态 worker 是否超过心跳假死阈值。

        空闲等待态（IDLE_WAIT，如 wait_until / 别处登录冷却 / 维护等待）绝不误杀。
        """
        with self._runtime_lock:
            if (
                not self._supervisor_enabled
                or run_id != self.run_id
                or self.started_func != "alas"
                or self.exit_result is not None
                or self._manual_stop_requested
                or self._heartbeat_mode != WorkerHeartbeatMode.ACTIVE
                or self._last_heartbeat_at <= 0.0
            ):
                return False
            ev = self._run_stop_event
            last_hb = self._last_heartbeat_at
        if os.environ.get("DEMO") == "1":
            return False
        if State._restart_requested or State._clearup or (ev is not None and ev.is_set()):
            return False
        cfg = self._get_cached_supervisor_config()
        if not cfg or not cfg.get("handle_error", False):
            return False
        timeout = cfg.get("heartbeat_timeout", 0.0)
        if timeout <= 0:
            return False
        return (time.monotonic() - last_hb) >= timeout

    def _should_auto_recover(self, run_id: str, process) -> bool:
        """判断已退出的 worker 是否满足父进程自动恢复条件。"""
        with self._runtime_lock:
            if (
                not self._supervisor_enabled
                or run_id != self.run_id
                or self.started_func != "alas"
                or self._manual_stop_requested
            ):
                return False
            exit_result = self.exit_result
            ev = self._run_stop_event
        if os.environ.get("DEMO") == "1":
            return False
        if State._restart_requested or State._clearup or (ev is not None and ev.is_set()):
            return False
        if exit_result in (
            WorkerResult.FINISHED,
            WorkerResult.MANUAL_STOP,
            WorkerResult.UPDATE,
            WorkerResult.STOPPED_BY_POLICY,
        ):
            return False
        try:
            exitcode = getattr(process, "exitcode", None)
        except (OSError, ValueError, AssertionError):
            exitcode = None
        if exit_result == WorkerResult.ERROR or exit_result is None or (
            isinstance(exitcode, int) and exitcode != 0
        ):
            cfg = read_instance_supervisor_config(self.config_name)
            return bool(cfg and cfg.get("handle_error", False))
        return False

    def trigger_supervisor_recovery(
        self,
        *,
        run_id: str | None = None,
        reason: str = "worker_crash",
        force_kill_worker: bool = False,
        force_stop_emulator: bool = False,
    ) -> bool:
        """在后台守护线程中启动一次防重入的父进程监督恢复闭环。"""
        with self._runtime_lock:
            if not self._supervisor_enabled or self._manual_stop_requested:
                return False
            target_run_id = self.run_id if run_id is None else run_id
            if target_run_id is None or target_run_id != self.run_id:
                return False
            if self.started_func != "alas":
                return False
            if self._supervisor_thread is not None and self._supervisor_thread.is_alive():
                return False
            generation = self._supervisor_generation
            cancel_event = self._supervisor_cancel
            started_at = self._run_started_at
            ev = self._run_stop_event
            failed_at = time.monotonic()

            thread = threading.Thread(
                target=self._supervisor_recover_worker,
                kwargs={
                    "failed_run_id": target_run_id,
                    "generation": generation,
                    "cancel_event": cancel_event,
                    "started_at": started_at,
                    "failed_at": failed_at,
                    "ev": ev,
                    "reason": reason,
                    "force_kill_worker": force_kill_worker,
                    "force_stop_emulator": force_stop_emulator,
                },
                daemon=True,
                name=f"supervisor-recover-{self.config_name}",
            )
            self._supervisor_thread = thread
        thread.start()
        return True

    def _run_emulator_force_stop_isolated(self) -> None:
        """在独立短命子进程中强停模拟器，避免父进程加载设备依赖。"""
        process = Process(
            target=run_emulator_force_stop,
            args=(self.config_name,),
        )
        try:
            process.start()
        except Exception:
            logger.exception(f"[监督器] [{self.config_name}] 启动独立强停模拟器子进程失败")
            return
        process.join(timeout=self.SUPERVISOR_EMULATOR_STOP_TIMEOUT)
        if self._is_process_alive(process):
            logger.warning(
                f"[监督器] [{self.config_name}] 强停模拟器子进程超过 "
                f"{self.SUPERVISOR_EMULATOR_STOP_TIMEOUT} 秒，正在终止"
            )
            stop_process_tree(process, name=f"supervisor-emu-stop {self.config_name}", timeout=1, kill_timeout=1)

    def _force_kill_worker_for_recovery_locked(self, failed_run_id: str) -> bool:
        """在生命周期锁内清理僵死或已退出的旧 worker 进程树与登记，不写 MANUAL_STOP。"""
        if self.run_id != failed_run_id:
            return False
        process = self._process
        local_alive = self._is_process_alive(process)
        if local_alive:
            pid, record, pid_verified = self._registered_worker(process.pid)
        else:
            pid, record, pid_verified = self._registered_worker()
        if local_alive and not self._is_process_alive(self._process):
            local_alive = False
        stopped = pid is None and not local_alive
        if not pid_verified:
            logger.error(
                f"[监督器] [{self.config_name}] worker 身份无法确认，放弃强杀并中止本次恢复"
            )
            return False
        if pid is not None:
            stopped = stop_process_tree(
                process if local_alive else None,
                record=record,
                name=f"worker {self.config_name}",
                timeout=3 if local_alive else 0,
            )
        if stopped:
            self._process = None
            stopped = self._unregister_process()
            if stopped:
                with self._runtime_lock:
                    self.exit_result = WorkerResult.ERROR
                    self.current_task = None
        return stopped

    def _supervisor_recover_worker(
        self,
        *,
        failed_run_id: str,
        generation: int,
        cancel_event: threading.Event,
        started_at: float | None,
        failed_at: float,
        ev: threading.Event | None,
        reason: str,
        force_kill_worker: bool,
        force_stop_emulator: bool,
    ) -> None:
        """父进程监督恢复线程主体：清理旧进程树 → 退避等待 → 重新拉起干净 worker。"""
        try:
            if (
                cancel_event.is_set()
                or State._restart_requested
                or State._clearup
                or (ev is not None and ev.is_set())
            ):
                return

            with self._get_lifecycle_lock(self.config_name):
                with self._runtime_lock:
                    if (
                        cancel_event.is_set()
                        or self._manual_stop_requested
                        or self._supervisor_generation != generation
                        or self.run_id != failed_run_id
                    ):
                        return
                cleaned = self._force_kill_worker_for_recovery_locked(failed_run_id)
                if not cleaned:
                    logger.error(
                        f"[监督器] [{self.config_name}] 旧 worker 进程树未能彻底结束，放弃自动重拉"
                    )
                    return

            cfg = read_instance_supervisor_config(self.config_name)
            if not cfg or not cfg.get("handle_error", False):
                logger.info(
                    f"[监督器] [{self.config_name}] Error.HandleError 已关闭或配置不可读，取消自动恢复"
                )
                return

            with self._runtime_lock:
                if (
                    started_at is not None
                    and (failed_at - started_at) >= self.SUPERVISOR_STABLE_RUNTIME
                ):
                    self._supervisor_failure_count = 0
                self._supervisor_failure_count += 1
                attempt = self._supervisor_failure_count

            delay = compute_backoff(attempt, self.SUPERVISOR_BACKOFF_SCHEDULE)
            logger.warning(
                f"[监督器] [{self.config_name}] 触发父进程自动恢复（原因={reason}，"
                f"第 {attempt} 次尝试，退避 {delay:.0f} 秒）"
            )
            self._append_renderable(
                Text(
                    f"[{self.config_name}] [监督器] 检测到异常（{reason}），"
                    f"将在 {delay:.0f} 秒后自动重启第 {attempt} 次\n"
                )
            )
            notify_supervisor_recovery(
                self.config_name, cfg, reason=reason, delay=delay, attempt=attempt
            )

            if force_stop_emulator and not cancel_event.is_set():
                self._run_emulator_force_stop_isolated()

            if delay > 0 and cancel_event.wait(timeout=delay):
                logger.info(f"[监督器] [{self.config_name}] 恢复退避期间收到取消信号，放弃重启")
                return

            if (
                cancel_event.is_set()
                or State._restart_requested
                or State._clearup
                or (ev is not None and ev.is_set())
            ):
                return

            cfg = read_instance_supervisor_config(self.config_name)
            if not cfg or not cfg.get("handle_error", False):
                logger.info(
                    f"[监督器] [{self.config_name}] 退避后检测到 Error.HandleError 已关闭，放弃重启"
                )
                return

            from module.api.protocol import ApiError

            try:
                self.start(
                    "alas",
                    ev=ev,
                    _from_supervisor=True,
                    _expected_generation=generation,
                )
            except ApiError as error:
                logger.error(
                    f"[监督器] [{self.config_name}] 自动拉起被阻止（{error.code}），停止本次恢复"
                )
            except Exception:
                logger.error(f"[监督器] [{self.config_name}] 自动拉起 worker 失败")
        finally:
            with self._runtime_lock:
                if self._supervisor_thread is threading.current_thread():
                    self._supervisor_thread = None

    def _append_renderable(self, renderable) -> None:
        """保存一条日志并在锁外通知订阅者，避免 UI 轮询造成批量刷新。

        Args:
            renderable: 待保存的日志渲染条目。
        """
        with self._runtime_lock:
            self.renderables.append(renderable)
            if len(self.renderables) > self.renderables_max_length:
                self.renderables = self.renderables[self.renderables_reduce_length :]
        from module.runtime.log_hub import hub
        hub.publish(self.config_name)

    def _drain_worker_queue(self, output, run_id, queue_lock=None) -> None:
        """已确认 worker 退出后排空队列，包含其最后一次同步 put。

        Args:
            output: 队列对象。
            run_id: 运行轮次 ID。
            queue_lock: 队列锁。
        """
        if queue_lock is None:
            queue_lock = self._queue_lock
        with queue_lock:
            while True:
                try:
                    message = output.get_nowait()
                except (queue.Empty, EOFError, OSError):
                    return
                self._consume_worker_message(message, run_id)

    def _thread_log_queue_handler(self, output, process, run_id, queue_lock=None) -> None:
        """后台线程持续从跨进程队列读取日志并分发。

        Args:
            output: 消息队列。
            process: 子进程句柄。
            run_id: 运行轮次 ID。
            queue_lock: 队列访问互斥锁。
        """
        # 锁与队列一起绑定本轮，旧线程的阻塞读取不影响新轮状态。
        if queue_lock is None:
            queue_lock = self._queue_lock
        last_hb_check = time.monotonic()
        while True:
            try:
                with queue_lock:
                    message = output.get(timeout=0.2)
                    self._consume_worker_message(message, run_id)
            except queue.Empty:
                # 检查本轮句柄，不取生命周期锁，避免 stop 持锁 join 时互相等待。
                if not self._is_process_alive(process):
                    self._drain_worker_queue(output, run_id, queue_lock)
                    if self._should_auto_recover(run_id, process):
                        self.trigger_supervisor_recovery(
                            run_id=run_id,
                            reason="worker_crash",
                            force_kill_worker=False,
                            force_stop_emulator=False,
                        )
                    elif not self._manual_stop_requested:
                        from module.runtime.supervisor import restore_emulator_window_if_needed

                        restore_emulator_window_if_needed(self.config_name)
                    break
                now = time.monotonic()
                if (now - last_hb_check) >= self.HEARTBEAT_CHECK_INTERVAL:
                    last_hb_check = now
                    if self._is_heartbeat_timed_out(run_id):
                        logger.critical(
                            f"[监督器] [{self.config_name}] worker 活跃态心跳长期停滞，疑似死锁或假死，"
                            f"将强杀进程树并触发自动恢复"
                        )
                        self.trigger_supervisor_recovery(
                            run_id=run_id,
                            reason="heartbeat_timeout",
                            force_kill_worker=True,
                            force_stop_emulator=True,
                        )
                        break
            except (EOFError, OSError):
                break
        logger.info("日志队列处理循环结束")

    @property
    def alive(self) -> bool:
        """判断当前实例工作进程是否处于存活状态。

        Returns:
            bool: 进程仍在存活运行返回 True，否则返回 False。
        """
        with self._get_lifecycle_lock(self.config_name):
            if self._is_process_alive(self._process):
                self._worker_observed = True
                return True
            pid, pid_verified = self._registered_pid()
            if pid is not None:
                self._worker_observed = True
            if not pid_verified:
                # 登记验证失败且本地句柄已死时，保守默认已退出，
                # 避免 alert 属性持续阻塞日志线程和状态展示。
                # start() 通过额外的 _registered_worker 检查防止重复启动。
                return False
            return pid is not None

    @property
    def state(self) -> int:
        """获取当前实例运行状态码。

        Returns:
            int: 1=运行中, 2=停止, 3=异常, 4=更新中。
        """
        override_state = self._get_state_override()
        if override_state is not None:
            return override_state
        # 整轮读取保持生命周期锁，避免把旧句柄退出码用于新轮事件。
        with self._get_lifecycle_lock(self.config_name):
            process = self._process
            if self.alive:
                return 1
            if self.run_id is not None:
                self._drain_worker_queue(self._renderable_queue, self.run_id)
            with self._runtime_lock:
                if self.exit_result == WorkerResult.MANUAL_STOP:
                    return 2
                if self.exit_result == WorkerResult.STOPPED_BY_POLICY:
                    return 3
                try:
                    exitcode = getattr(process, "exitcode", None)
                except (OSError, ValueError, AssertionError):
                    exitcode = None
                if isinstance(exitcode, int) and exitcode != 0:
                    return 3
                if self.exit_result == WorkerResult.UPDATE:
                    return 4
                if self.exit_result == WorkerResult.FINISHED:
                    return 2
                # 从未启动的实例默认停止；缺失最终结果的退出一律视为异常。
                if self.run_id is None and self.exit_result is None and not self._worker_observed:
                    return 2
                return 3

    @classmethod
    def get_manager(cls, config_name: str) -> "ProcessManager":
        """获取指定配置名称的进程管理器，不存在时自动创建。

        Args:
            config_name: 配置实例名称（如 'alas'）。

        Returns:
            ProcessManager: 对应的 ProcessManager 实例。
        """
        with cls._managers_lock:
            if config_name not in cls._processes:
                cls._processes[config_name] = ProcessManager(config_name)
            return cls._processes[config_name]

    @classmethod
    def is_running(cls, config_name: str) -> bool:
        """检查指定配置实例是否正在运行。

        Args:
            config_name: 配置实例名称。

        Returns:
            bool: 处于运行状态返回 True，否则返回 False。
        """
        with cls._managers_lock:
            manager = cls._processes.get(config_name)
        return manager is not None and manager.alive

    @classmethod
    def remove_manager(cls, config_name: str) -> None:
        """移除指定配置实例的进程管理器缓存。

        Args:
            config_name: 配置实例名称。
        """
        with cls._managers_lock:
            manager = cls._processes.pop(config_name, None)
        if manager is not None:
            manager.cancel_supervisor(manual_stop=True)

    @staticmethod
    def run_process(
        config_name: str,
        func: str | IslandWalkRequest,
        q: queue.Queue[ConsoleRenderable | TaskEvent | HeartbeatEvent | ExitEvent],
        e: threading.Event | None = None,
        preview_queue=None,
        run_id: str = None,
        account_key=None,
        business_directory=None,
        memory_restart_event=None,
        preview_enabled_event=None,
    ) -> None:
        """工作子进程的主入口点函数。

        统一发布最终结果，包括调度器通过 SystemExit 退出的路径。

        Args:
            config_name: 配置实例名称。
            func: 执行的任务或模块名。
            q: 跨进程消息与日志队列。
            e: 停止通知同步事件。
            preview_queue: 预览帧队列。
            run_id: 运行轮次 ID。
            account_key: 解密注入的账号密钥。
            business_directory: 父进程实际使用的普通总库目录。
            memory_restart_event: 可选的父进程内存水位计划重启通知事件。
        """
        result = WorkerResult.ERROR
        try:
            # 在校验数据库、导入任务或注入账号之前就能报告初始化失败。
            set_func_logger(func=q.put)
            try:
                set_file_logger(name=config_name)
            except OSError:
                logger.warning('[%s] 无法写入实例文件日志，继续通过 WebUI 输出', config_name)
            from module.runtime.worker_events import initialize
            initialize(q.put, run_id)
            if account_key is not None:
                from module.runtime.account_vault import vault
                vault.keys[config_name] = account_key
            try:
                prepare_statistics(business_directory)
            except Exception as exc:
                logger.warning(
                    '[%s] 普通业务数据库初始化失败，主进程继续启动（统计与数据库持久化将降级）：%s: %s',
                    config_name,
                    type(exc).__name__,
                    exc,
                )
            result = ProcessManager._run_process(
                config_name,
                func,
                q,
                e,
                preview_queue,
                run_id,
                memory_restart_event,
                preview_enabled_event,
            )
        except SystemExit as exc:
            if exc.code in (None, 0):
                result = WorkerResult.UPDATE if e is not None and e.is_set() else WorkerResult.FINISHED
            elif is_policy_stop():
                result = WorkerResult.STOPPED_BY_POLICY
            raise
        except Exception as exc:
            logger.exception(exc)
        finally:
            q.put(ExitEvent(run_id, result))

    @staticmethod
    def _run_process(
        config_name: str,
        func: str | IslandWalkRequest,
        q,
        e,
        preview_queue,
        run_id,
        memory_restart_event=None,
        preview_enabled_event=None,
    ) -> WorkerResult:
        """子进程执行具体业务的核心流程。

        Args:
            config_name: 配置实例名称。
            func: 执行的任务或模块名称。
            q: 日志输出队列。
            e: 退出事件。
            preview_queue: 预览帧输出队列。
            run_id: 运行轮次 ID。

        Returns:
            WorkerResult: 执行最终结果状态。
        """
        import sys

        if sys.platform != "win32":
            import resource

            try:
                _soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                _target = (
                    65536 if _hard == resource.RLIM_INFINITY else min(65536, _hard)
                )
                if _soft < _target:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (_target, _hard))
            except Exception:
                pass
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--electron",
            action="store_true",
            help="由 Electron 客户端运行时启用此参数。",
        )
        args, _ = parser.parse_known_args()
        State.electron = args.electron

        if State.electron or os.environ.get("AZURPILOT_TUI") == "1":
            # 运行于 Electron 或 TUI 终端界面时，关闭控制台日志避免污染终端渲染
            set_console_logger(False)
        if preview_queue is not None:
            from module.runtime.preview import initialize
            initialize(config_name, preview_queue, q.put, run_id, enabled_event=preview_enabled_event)

        if os.environ.get("DEMO") == "1":
            logger.info("[WebUI-进程] 日志3")
            time.sleep(1)
            logger.info("[WebUI-进程] 日志2")
            time.sleep(1)
            logger.info("[WebUI-进程] 日志1")
            time.sleep(1)
            logger.info("[WebUI] 此版本为演示用途")
            return WorkerResult.FINISHED

        from module.config.config import AzurLaneConfig

        # 设置环境变量，使预加载模块（如 al_ocr.py）可以提前读取配置
        os.environ["ALAS_CONFIG_NAME"] = config_name

        if e is not None:
            AzurLaneConfig.stop_event = e
        try:
            # 运行 AzurPilot
            single_task = False
            if func == "alas":
                from alas import AzurLaneAutoScript

                if e is not None:
                    AzurLaneAutoScript.stop_event = e
                AzurLaneAutoScript.memory_restart_event = memory_restart_event
                task_result = AzurLaneAutoScript(config_name=config_name).loop()
            elif isinstance(func, IslandWalkRequest):
                from module.island.walk_playback import run_island_walk

                task_result = run_island_walk(config_name, func.route)
            elif func in get_available_func():
                from alas import AzurLaneAutoScript

                single_task = True
                task_result = AzurLaneAutoScript(config_name=config_name).run(
                    inflection.underscore(func), skip_first_screenshot=True
                )
            elif func in get_available_mod():
                mod = load_mod(func)

                if mod is None:
                    logger.critical(f"[WebUI] 无法加载功能模块：{func}")
                    return WorkerResult.ERROR

                if e is not None:
                    mod.set_stop_event(e)
                task_result = mod.loop(config_name)
            elif func in get_available_mod_func():
                task_result = getattr(load_mod(get_func_mod(func)), inflection.underscore(func))(
                    config_name
                )
            else:
                logger.critical(
                    f"[WebUI] 杂鱼大叔，连功能模块都找不到吗？{func} 这种东西根本不存在啦~"
                )
                return WorkerResult.ERROR
            if task_result is False or (single_task and task_result == "recoverable"):
                return WorkerResult.STOPPED_BY_POLICY if is_policy_stop() else WorkerResult.ERROR
            if e is not None and e.is_set():
                logger.info(f"[{config_name}] exited. Reason: Update\n")
                return WorkerResult.UPDATE
            else:
                logger.info(f"[{config_name}] exited. Reason: Finish\n")
                return WorkerResult.FINISHED
        except Exception as ex:
            logger.exception(ex)
            return WorkerResult.ERROR

    @classmethod
    def running_instances(cls) -> List["ProcessManager"]:
        """获取所有当前正在运行的实例的进程管理器列表。

        Returns:
            List[ProcessManager]: 存活运行中的进程管理器列表。
        """
        with cls._managers_lock:
            names = set(cls._processes)
        try:
            names.update(get_workers(os.getpid()))
        except RuntimeError as exc:
            logger.warning(f"无法读取 worker 身份登记: {exc}")
        if State.process_registry is not None:
            names.update(State.process_registry.keys())
        return [cls.get_manager(name) for name in names if cls.get_manager(name).alive]

    @staticmethod
    def restart_processes(
        instances: Sequence[Union["ProcessManager", str]] | None = None,
        ev: threading.Event | None = None,
    ) -> None:
        """更新重载后（或更新失败时），重启所有更新前正在运行的 AzurPilot 实例。

        Args:
            instances: 需要重启的实例列表，元素为 ProcessManager 或配置名称字符串。
            ev: 用于通知子进程执行更新的事件对象。
        """
        logger.hr("[WebUI-进程管理] 重启 AzurPilot")

        # 加载 MOD_CONFIG_DICT
        list_mod_instance()

        if instances is None:
            instances = []

        _instances: set[ProcessManager] = set()

        for instance in instances:
            if isinstance(instance, str):
                _instances.add(ProcessManager.get_manager(instance))
            elif isinstance(instance, ProcessManager):
                _instances.add(instance)

        try:
            with open("./config/reloadalas", mode="r", encoding="utf-8") as f:
                for line in f.readlines():
                    line = line.strip()
                    if line and memory_governs(line):
                        # 开了记忆运行的实例由启动清单按记忆决定，不由这份更新前缓存恢复
                        logger.info(f'[WebUI-进程管理] [{line}] 已开启记忆运行，交由启动清单恢复')
                        continue
                    _instances.add(ProcessManager.get_manager(line))
        except FileNotFoundError:
            pass

        from module.api.protocol import ApiError

        for process in _instances:
            logger.info(f"启动中 [{process.config_name}]")
            try:
                process.start(func=get_config_mod(process.config_name), ev=ev)
            except ApiError as error:
                process.exit_result = WorkerResult.ERROR
                logger.error(f'[{process.config_name}] 自动恢复被阻止（{error.code}）；请在 WebUI 检查账号管理，其他实例继续启动')
            except Exception:
                process.exit_result = WorkerResult.ERROR
                # 启动异常可能带有账号上下文，只记录安全的通用说明。
                logger.error(f'[{process.config_name}] 自动恢复失败；该实例保持停止，其他实例和 WebUI 继续启动')

        try:
            os.remove("./config/reloadalas")
        except:
            pass
        logger.info("[WebUI-进程管理] 启动 AzurPilot 完成")
