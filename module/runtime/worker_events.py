"""Worker 的任务边界、心跳与最终结果定义，通过已有可靠进程间队列传递。"""

from dataclasses import dataclass
from enum import StrEnum
import threading
import time
from typing import Any, Callable, Optional


class WorkerResult(StrEnum):
    """Worker 运行结束状态枚举。

    Attributes:
        FINISHED: 正常执行完毕退出。
        MANUAL_STOP: 用户手动触发停止。
        UPDATE: 触发自动更新导致退出。
        STOPPED_BY_POLICY: 命中用户保护策略或配置致命错误（如关闭异常处理、敏感任务停机、配置损坏）主动退出，禁止父进程自动重拉。
        ERROR: 出现未捕获异常或可恢复崩溃退出，允许父进程监督按策略退避重拉。
    """
    FINISHED = "finished"
    MANUAL_STOP = "manual_stop"
    UPDATE = "update"
    STOPPED_BY_POLICY = "stopped_by_policy"
    ERROR = "error"


class WorkerHeartbeatMode(StrEnum):
    """Worker 心跳阶段模式。

    Attributes:
        ACTIVE: 正在执行调度、初始化或业务任务，心跳长期停滞表示进程可能死锁或假死。
        IDLE_WAIT: 处于合法的空闲等待（如 wait_until、别处登录冷却、维护等待或退避休眠），
            父进程不得按活跃态假死阈值误杀。
    """
    ACTIVE = "active"
    IDLE_WAIT = "idle_wait"


@dataclass(frozen=True)
class TaskEvent:
    """Worker 切换当前任务事件。

    Attributes:
        run_id: 实例运行生命周期标识。
        command: 当前切换执行的任务命令名称。
    """
    run_id: Optional[str]
    command: Optional[str]


@dataclass(frozen=True)
class HeartbeatEvent:
    """Worker 活性心跳事件。

    Attributes:
        run_id: 实例运行生命周期标识。
        mode: 当前所处阶段（活跃执行态或合法空闲等待态）。
        detail: 可选的阶段说明，仅用于诊断日志。
    """
    run_id: Optional[str]
    mode: WorkerHeartbeatMode = WorkerHeartbeatMode.ACTIVE
    detail: Optional[str] = None


@dataclass(frozen=True)
class ExitEvent:
    """Worker 退出事件。

    Attributes:
        run_id: 实例运行生命周期标识。
        result: 最终退出状态结果枚举。
    """
    run_id: Optional[str]
    result: WorkerResult


_sink: Optional[Callable[[Any], None]] = None
_run_id: Optional[str] = None
_policy_stop_reason: Optional[str] = None
_last_heartbeat_at: float = 0.0
_last_heartbeat_mode: Optional[WorkerHeartbeatMode] = None
_heartbeat_lock = threading.Lock()


def initialize(sink: Optional[Callable[[Any], None]], run_id: Optional[str]) -> None:
    """仅在 worker 子进程中安装事件输出通道，独立脚本保持无操作。

    Args:
        sink: 接收事件消息的回调或队列管道方法。
        run_id: 当前子进程绑定的运行生命周期标识。
    """
    global _sink, _run_id, _policy_stop_reason, _last_heartbeat_at, _last_heartbeat_mode
    with _heartbeat_lock:
        _sink = sink
        _run_id = run_id
        _policy_stop_reason = None
        _last_heartbeat_at = 0.0
        _last_heartbeat_mode = None


def set_task(command: Optional[str]) -> None:
    """向事件通道发布当前任务切换通知。

    Args:
        command: 切换的目标任务命令名称。
    """
    sink = _sink
    if sink is not None:
        sink(TaskEvent(_run_id, command))


def heartbeat(
    mode: WorkerHeartbeatMode | str = WorkerHeartbeatMode.ACTIVE,
    detail: Optional[str] = None,
    *,
    min_interval: float = 0.0,
) -> bool:
    """向父进程发送结构化心跳，支持按同模式节流避免高频截图压垮队列。

    模式切换（如 active <-> idle_wait）会忽略节流立即发送，确保父进程实时感知
    等待态与执行态边界。未安装通道（独立 CLI / 单测）时安静返回 False。

    Args:
        mode: 心跳阶段模式。
        detail: 可选阶段标识。
        min_interval: 同模式下的最小发送间隔（秒）。

    Returns:
        bool: 实际写入事件通道返回 True，被节流或未安装通道返回 False。
    """
    global _last_heartbeat_at, _last_heartbeat_mode
    normalized = WorkerHeartbeatMode(mode)
    with _heartbeat_lock:
        sink = _sink
        run_id = _run_id
        if sink is None:
            return False
        now = time.monotonic()
        if (
            min_interval > 0
            and _last_heartbeat_mode == normalized
            and _last_heartbeat_at > 0.0
            and (now - _last_heartbeat_at) < min_interval
        ):
            return False
        _last_heartbeat_at = now
        _last_heartbeat_mode = normalized
    try:
        sink(HeartbeatEvent(run_id, normalized, detail))
        return True
    except (OSError, EOFError, BrokenPipeError):
        return False


def mark_policy_stop(reason: str = "", *, emit_immediately: bool = False) -> None:
    """标记当前 worker 因保护策略或致命配置错误退出，禁止父进程自动重拉。

    对于调用 ``os._exit()`` 而跳过 ``finally`` 的路径，设置 ``emit_immediately=True``
    可在进程硬退出前直接将 ``STOPPED_BY_POLICY`` 推入事件队列。

    Args:
        reason: 策略停机原因标识。
        emit_immediately: 是否立即同步向事件通道写入 ExitEvent。
    """
    global _policy_stop_reason
    with _heartbeat_lock:
        _policy_stop_reason = reason or "policy"
        sink = _sink
        run_id = _run_id
    if emit_immediately and sink is not None:
        try:
            sink(ExitEvent(run_id, WorkerResult.STOPPED_BY_POLICY))
        except (OSError, EOFError, BrokenPipeError):
            pass


def is_policy_stop() -> bool:
    """返回当前 worker 是否已标记为策略性停机。"""
    return _policy_stop_reason is not None


def get_policy_stop_reason() -> Optional[str]:
    """返回策略性停机原因标识；未标记时返回 None。"""
    return _policy_stop_reason
