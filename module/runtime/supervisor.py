"""父进程侧 Worker 监督策略、通知辅助与内存水位预警监控。

本模块运行在 WebUI 父进程中，不直接实例化 ``AzurLaneConfig`` 或设备连接，
避免在父进程里触发配置自动写回或加载重量级设备依赖。需要操作模拟器时，
统一通过独立的短命子进程隔离执行。
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

import inflection

from module.base.runtime_params import (
    MEMORY_RESTART_COOLDOWN,
    MEMORY_RESTART_GRACE_SECONDS,
    SUPERVISOR_BACKOFF_SCHEDULE,
    WORKER_HEARTBEAT_TIMEOUT,
)
from module.config.utils import filepath_config
from module.logger import logger, set_file_logger


def _deep_read(data: dict, *keys: str, default: Any = None) -> Any:
    """安全读取嵌套字典字段。"""
    current: Any = data
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return default
        current = current[key]
    return current


def _as_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed


def read_instance_supervisor_config(config_name: str) -> dict | None:
    """直接以只读方式解析实例配置 JSON，供父进程监督决策使用。

    配置文件缺失或 JSON 损坏时返回 None，避免父进程对损坏配置反复拉起死循环。

    Args:
        config_name: 实例名称。

    Returns:
        dict | None: 监督与内存监控相关字段字典；无法读取或损坏时返回 None。
    """
    try:
        path = filepath_config(config_name)
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    return {
        "handle_error": bool(_deep_read(data, "Alas", "Error", "HandleError", default=True)),
        "low_push_mode": bool(_deep_read(data, "Alas", "Error", "LowPushMode", default=False)),
        "one_push_config": str(
            _deep_read(data, "Alas", "Error", "OnePushConfig", default="provider: null")
            or "provider: null"
        ),
        "strict_restart": bool(_deep_read(data, "Alas", "Error", "StrictRestart", default=False)),
        "heartbeat_timeout": max(
            0.0,
            _as_float(
                _deep_read(
                    data, "RunParams", "Watchdog", "WorkerHeartbeatTimeout",
                    default=WORKER_HEARTBEAT_TIMEOUT,
                ),
                float(WORKER_HEARTBEAT_TIMEOUT),
            ),
        ),
        "memory_restart_enable": bool(
            _deep_read(data, "Alas", "EmulatorManagement", "MemoryRestartEnable", default=False)
        ),
        "emulator_memory_limit_mb": max(
            0.0,
            _as_float(
                _deep_read(data, "Alas", "EmulatorManagement", "EmulatorMemoryLimitMB", default=0),
                0.0,
            ),
        ),
        "system_memory_limit_percent": max(
            0.0,
            _as_float(
                _deep_read(
                    data, "Alas", "EmulatorManagement", "SystemMemoryLimitPercent", default=90
                ),
                90.0,
            ),
        ),
        "memory_over_limit_duration": max(
            1.0,
            _as_float(
                _deep_read(
                    data, "Alas", "EmulatorManagement", "MemoryOverLimitDuration", default=60
                ),
                60.0,
            ),
        ),
        "hide_emulator_window": bool(
            _deep_read(data, "Alas", "EmulatorManagement", "HideEmulatorWindow", default=False)
        ),
        "emulator_type": str(_deep_read(data, "Alas", "EmulatorInfo", "Emulator", default="") or ""),
        "emulator_name": str(_deep_read(data, "Alas", "EmulatorInfo", "name", default="") or ""),
        "emulator_path": str(_deep_read(data, "Alas", "EmulatorInfo", "path", default="") or ""),
        "emulator_serial": str(_deep_read(data, "Alas", "Emulator", "Serial", default="auto") or "auto"),
        "raw_data": data,
    }


def is_task_sensitive(cfg: dict | None, task_name: str | None) -> bool:
    """判断当前正在执行的任务是否配置为敏感任务。"""
    if not cfg or not task_name:
        return False
    raw = cfg.get("raw_data")
    if not isinstance(raw, dict):
        return False
    camelize = inflection.camelize(inflection.underscore(task_name))
    return bool(_deep_read(raw, camelize, "Scheduler", "Sensitive", default=False))


def compute_backoff(
    failure_count: int,
    schedule: tuple[float, ...] = SUPERVISOR_BACKOFF_SCHEDULE,
) -> float:
    """按连续失败次数（从 1 开始）计算退避等待秒数。"""
    if not schedule:
        return 0.0
    index = min(max(int(failure_count) - 1, 0), len(schedule) - 1)
    return float(schedule[index])


def notify_supervisor_recovery(
    config_name: str,
    cfg: dict | None,
    *,
    reason: str,
    delay: float,
    attempt: int,
) -> bool:
    """在父进程拉起 worker 前发送恢复通知，严格遵守 ``Error.LowPushMode``。

    Returns:
        bool: 实际发起推送返回 True，被低推送量模式跳过或配置不可用返回 False。
    """
    if not cfg:
        return False
    if cfg.get("low_push_mode", False):
        logger.info(
            f"[监督器] [{config_name}] 低推送量模式：跳过父进程自动恢复推送（原因={reason}）"
        )
        return False

    reason_text = {
        "worker_crash": "工作进程意外崩溃或被强杀",
        "heartbeat_timeout": "工作进程心跳停滞疑似死锁，已强杀进程树",
        "oom_restart": "内存水位持续超限且工作进程未及时响应，已强制重启",
    }.get(reason, reason)
    title = f"AzurPilot <{config_name}> 自动恢复"
    content = (
        f"<{config_name}> {reason_text}，父进程将在 {int(delay)} 秒后自动重启"
        f"（第 {attempt} 次恢复尝试）"
    )
    try:
        from module.notify import handle_notify, notify_webui

        handle_notify(cfg.get("one_push_config", "provider: null"), title=title, content=content)
        notify_webui(config_name, title=title, content=content)
        return True
    except Exception as exc:
        logger.warning(f"[监督器] [{config_name}] 自动恢复通知失败，已忽略: {exc}")
        return False


def run_emulator_force_stop(config_name: str) -> None:
    """独立短命子进程入口：在父进程重启假死/OOM worker 前强制停止对应模拟器实例。

    仅操作本机可管理的非 SSH 模拟器实例，单实例精准硬杀兜底由平台层保障。
    """
    try:
        set_file_logger(name=config_name)
        from module.config.config import AzurLaneConfig
        from module.device.platform import Platform

        config = AzurLaneConfig(config_name=config_name)
        platform = Platform(config, connect=False)
        instance = platform.emulator_instance
        if instance is None or getattr(instance, "type", "") == "SSH":
            logger.info(f"[监督器] [{config_name}] 无本地可管理模拟器实例，跳过强制停机")
            return
        logger.info(f"[监督器] [{config_name}] 正在停止僵死/异常模拟器实例 {instance.name}")
        platform.emulator_stop()
    except Exception:
        logger.exception(f"[监督器] [{config_name}] 独立强停模拟器子进程执行失败")


def _extract_mumu12_index(emulator_name: str) -> int | None:
    """从 MuMu12 实例名（如 MuMuPlayer-12.0-1）提取实例索引。"""
    if not emulator_name:
        return None
    try:
        tail = emulator_name.rsplit("-", 1)[-1]
        return int(tail)
    except (ValueError, TypeError):
        return None


def _extract_ldplayer_index(emulator_name: str) -> int | None:
    """从雷电实例名（如 leidian0）提取实例索引。"""
    if not emulator_name:
        return None
    import re

    match = re.search(r"leidian(\d+)", emulator_name)
    if not match:
        return None
    return int(match.group(1))


def run_emulator_show_window(config_name: str) -> None:
    """独立短命子进程入口：为非直连快路径模拟器恢复显示前端窗口。"""
    try:
        set_file_logger(name=config_name)
        from module.config.config import AzurLaneConfig
        from module.device.platform import Platform

        config = AzurLaneConfig(config_name=config_name)
        if getattr(config, "EmulatorManagement_HideEmulatorWindow", False) is not True:
            return
        Platform(config, connect=False).emulator_show_window()
    except Exception:
        logger.exception(f"[监督器] [{config_name}] 独立恢复显示模拟器窗口子进程失败")


def restore_emulator_window_if_needed(config_name: str) -> bool:
    """父进程侧轻量恢复显示已隐藏的模拟器前端窗口。

    仅在 Windows 且实例配置启用了 ``EmulatorManagement.HideEmulatorWindow`` 时生效。
    MuMu12 与雷电模拟器优先在父进程直接调用对应只读/显示指令，不实例化
    ``AzurLaneConfig`` 或建立 ADB 连接；其它本地 Windows 模拟器通过独立短命子进程执行。
    """
    if os.name != "nt":
        return False
    cfg = read_instance_supervisor_config(config_name)
    if not cfg or not cfg.get("hide_emulator_window"):
        return False

    emu_type = cfg.get("emulator_type", "")
    if emu_type == "SSH":
        return False

    emu_name = cfg.get("emulator_name", "")
    emu_path = cfg.get("emulator_path", "")
    emu_serial = cfg.get("emulator_serial", "")

    try:
        from module.device.platform.platform_base import serial_to_id
        from module.device.platform.platform_windows import PlatformWindows, show_window

        if emu_type == "MuMuPlayer12" and emu_path:
            index = _extract_mumu12_index(emu_name)
            if index is None:
                index = serial_to_id(emu_serial)
            if index is not None:
                info = PlatformWindows._query_mumu12_instances(emu_path, timeout=5)
                if isinstance(info, dict):
                    entry = info.get(str(index))
                    if isinstance(entry, dict) and not entry.get("is_process_started"):
                        logger.info(
                            f"[监督器] [{config_name}] MuMu12 实例 {index} 未在运行，跳过恢复显示窗口"
                        )
                        return False
                return bool(PlatformWindows._show_mumu12_window(emu_path, index, timeout=5))

        if emu_type in ("LDPlayer3", "LDPlayer4", "LDPlayer9", "LDPlayer14") and emu_path:
            index = _extract_ldplayer_index(emu_name)
            if index is not None:
                hwnd, pid, _ = PlatformWindows._query_ldplayer_window(emu_path, index)
                if hwnd > 0 and pid > 0:
                    logger.info(
                        f"[监督器] [{config_name}] 恢复显示雷电实例 {index} 前端窗口: {hwnd}"
                    )
                    show_window(hwnd)
                    return True
                return False

        # 其它本地模拟器或配置尚未写入完整路径时，用短命子进程隔离加载配置与平台层。
        from multiprocessing import Process

        proc = Process(target=run_emulator_show_window, args=(config_name,))
        proc.start()
        proc.join(timeout=8)
        if proc.is_alive():
            try:
                proc.terminate()
                proc.join(timeout=2)
            except Exception:
                pass
            logger.warning(f"[监督器] [{config_name}] 恢复显示模拟器窗口子进程超时")
            return False
        return proc.exitcode == 0
    except Exception as exc:
        logger.warning(f"[监督器] [{config_name}] 恢复显示模拟器窗口失败，已忽略: {exc}")
        return False


class MemoryPressureMonitor:
    """父进程侧内存水位监控器。

    周期性检查已启用 ``EmulatorManagement.MemoryRestartEnable`` 的运行实例：
    - 单个 MuMu12 实例专属进程 RSS 是否超过 ``EmulatorMemoryLimitMB``；
    - 或整机内存占用率是否超过 ``SystemMemoryLimitPercent``。

    连续超限达到 ``MemoryOverLimitDuration`` 秒后，在非敏感任务时优先向 worker
    发出计划重启信号（不计错误、不存错误现场）；若宽限期内 worker 未响应，则由
    父进程监督强杀 worker 并触发单实例精准硬杀后重拉。
    """

    MUMU_INFO_CACHE_TTL = 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}
        self._mumu_info_cache: dict[str, tuple[float, dict | None]] = {}

    def reset_instance(self, config_name: str) -> None:
        """清除指定实例的内存监控状态（停止或重新启动时调用）。"""
        with self._lock:
            self._states.pop(config_name, None)

    def _get_cached_mumu12_info(self, exe: str, now: float) -> dict | None:
        """短暂缓存 MuMuManager info 查询，避免高频轮询反复拉起子进程。"""
        if not exe or os.name != "nt":
            return None
        with self._lock:
            cached = self._mumu_info_cache.get(exe)
            if cached is not None and (now - cached[0]) < self.MUMU_INFO_CACHE_TTL:
                return cached[1]
        try:
            from module.device.platform.platform_windows import PlatformWindows

            info = PlatformWindows._query_mumu12_instances(exe, timeout=10)
        except Exception:
            info = None
        with self._lock:
            self._mumu_info_cache[exe] = (now, info)
        return info

    def measure_emulator_memory_mb(self, cfg: dict, now: float) -> float | None:
        """采集单个模拟器实例独占进程的内存 RSS 总和（MB）。

        目前针对 Windows MuMu12 做严格的多开隔离统计（排除共享主窗口与其它实例 PID）。
        无法确认归属时返回 None，避免误判。
        """
        if os.name != "nt":
            return None
        emu_type = cfg.get("emulator_type", "")
        if emu_type != "MuMuPlayer12":
            return None
        emu_name = cfg.get("emulator_name", "")
        emu_path = cfg.get("emulator_path", "")
        index = _extract_mumu12_index(emu_name)
        if index is None:
            return None
        try:
            import psutil
            from module.device.platform.platform_windows import PlatformWindows

            info = self._get_cached_mumu12_info(emu_path, now)
            target_pids, _ = PlatformWindows._mumu12_instance_pids(
                exe=emu_path,
                index=index,
                info=info,
                instance_name=emu_name,
            )
            if not target_pids:
                return None
            total_bytes = 0
            for pid in target_pids:
                try:
                    total_bytes += psutil.Process(pid).memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    continue
            return total_bytes / (1024 * 1024)
        except Exception:
            return None

    @staticmethod
    def measure_system_memory_percent() -> float | None:
        """采集整机物理内存使用率（0~100）。"""
        try:
            import psutil

            return float(psutil.virtual_memory().percent)
        except Exception:
            return None

    def check_instance(self, manager, now: float | None = None) -> str:
        """检查单个实例的内存水位并按状态机推进预警与恢复。"""
        now = time.monotonic() if now is None else now
        config_name = manager.config_name
        if manager.started_func != "alas" or not manager.alive:
            self.reset_instance(config_name)
            return "not_running"

        cfg = read_instance_supervisor_config(config_name)
        if not cfg or not cfg.get("memory_restart_enable"):
            self.reset_instance(config_name)
            return "disabled"

        with self._lock:
            state = self._states.setdefault(
                config_name,
                {
                    "over_since": None,
                    "last_trigger_at": None,
                    "pending_grace_since": None,
                    "pending_run_id": None,
                    "deferred_logged": False,
                },
            )

            # 若实例已切换到新一轮 run_id，清理上一轮的待响应宽限状态
            if state["pending_run_id"] is not None and state["pending_run_id"] != manager.run_id:
                state["pending_grace_since"] = None
                state["pending_run_id"] = None
                state["over_since"] = None
                state["deferred_logged"] = False

            # Phase 2：检查此前发出的计划重启信号是否已被 worker 消费
            if state["pending_grace_since"] is not None:
                if not manager.has_pending_memory_restart():
                    state["pending_grace_since"] = None
                    state["pending_run_id"] = None
                    state["over_since"] = None
                    state["last_trigger_at"] = now
                    return "acknowledged"
                if (now - state["pending_grace_since"]) >= MEMORY_RESTART_GRACE_SECONDS:
                    run_id = manager.run_id
                    state["pending_grace_since"] = None
                    state["pending_run_id"] = None
                    state["over_since"] = None
                    state["last_trigger_at"] = now
                    escalate = True
                else:
                    return "waiting_grace"
            else:
                escalate = False

        if escalate:
            logger.warning(
                f"[监督器][内存预警] [{config_name}] worker 在 "
                f"{MEMORY_RESTART_GRACE_SECONDS} 秒内未响应计划内存重启信号，"
                f"升级为父进程强杀并单实例硬杀模拟器重拉"
            )
            manager.trigger_supervisor_recovery(
                run_id=run_id,
                reason="oom_restart",
                force_kill_worker=True,
                force_stop_emulator=True,
            )
            return "escalated"

        with self._lock:
            last_trigger = state["last_trigger_at"]
            if last_trigger is not None and (now - last_trigger) < MEMORY_RESTART_COOLDOWN:
                return "cooldown"

        reasons: list[str] = []
        emu_limit = cfg.get("emulator_memory_limit_mb", 0.0)
        if emu_limit > 0:
            rss_mb = self.measure_emulator_memory_mb(cfg, now)
            if rss_mb is not None and rss_mb >= emu_limit:
                reasons.append(f"单实例模拟器内存 {rss_mb:.0f} MB >= {emu_limit:.0f} MB")

        sys_limit = cfg.get("system_memory_limit_percent", 0.0)
        if sys_limit > 0:
            sys_pct = self.measure_system_memory_percent()
            if sys_pct is not None and sys_pct >= sys_limit:
                reasons.append(f"整机内存占用 {sys_pct:.1f}% >= {sys_limit:.0f}%")

        if not reasons:
            with self._lock:
                state["over_since"] = None
                state["deferred_logged"] = False
            return "ok"

        duration_limit = cfg.get("memory_over_limit_duration", 60.0)
        with self._lock:
            if state["over_since"] is None:
                state["over_since"] = now
                state["deferred_logged"] = False
            elapsed = now - state["over_since"]
            if elapsed < duration_limit:
                return "warning"

        reason_detail = "；".join(reasons)
        current_task = manager.current_task
        if is_task_sensitive(cfg, current_task):
            with self._lock:
                should_log = not state["deferred_logged"]
                state["deferred_logged"] = True
            if should_log:
                logger.info(
                    f"[监督器][内存预警] [{config_name}] 触发内存预警（{reason_detail}），"
                    f"但当前任务 `{current_task}` 为敏感任务，延后至任务结束后再重启"
                )
            return "deferred_sensitive"

        logger.warning(
            f"[监督器][内存预警] [{config_name}] 内存持续超限 {int(elapsed)} 秒"
            f"（{reason_detail}），通知 worker 走计划重启通道重启模拟器"
        )
        if manager.request_memory_planned_restart(reason_detail):
            with self._lock:
                state["pending_grace_since"] = now
                state["pending_run_id"] = manager.run_id
                state["deferred_logged"] = False
            return "requested_planned_restart"

        # worker 没有绑定内存重启事件（兼容降级）：直接走父进程监督恢复
        with self._lock:
            state["over_since"] = None
            state["last_trigger_at"] = now
        manager.trigger_supervisor_recovery(
            run_id=manager.run_id,
            reason="oom_restart",
            force_kill_worker=True,
            force_stop_emulator=True,
        )
        return "escalated"

    def check_all(self) -> None:
        """巡检当前全部已登记的 ProcessManager 实例。"""
        from module.runtime.process_manager import ProcessManager

        with ProcessManager._managers_lock:
            managers = list(ProcessManager._processes.values())
        for manager in managers:
            try:
                self.check_instance(manager)
            except Exception as exc:
                logger.warning(
                    f"[监督器][内存预警] 巡检实例 [{manager.config_name}] 失败，已跳过: {exc}"
                )


memory_monitor = MemoryPressureMonitor()
