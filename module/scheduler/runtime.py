"""原生调度运行时宿主：挂载原调度石油控制并与任务生命周期衔接。"""
import sqlite3
import time

from module.persistence.migration import MigrationError
from module.scheduler.store import ProgramStore

STORAGE_ERRORS = (OSError, sqlite3.Error, ValueError, TimeoutError, MigrationError)
STORAGE_WARN_INTERVAL_SECONDS = 60.0


class SchedulerRuntime:
    def __init__(self, script, directory=None):
        self.script, self.store = script, ProgramStore(directory)
        self.mode = 'native'
        self.overlay = {}
        self._storage_warned = {}
        from module.scheduler.oil_control import NativeOilControl
        self.oil_control = NativeOilControl(self)

    def _warn_storage(self, key, message):
        """对重复出现的数据库告警做节流，避免故障期间刷屏。"""
        current = time.monotonic()
        last = self._storage_warned.get(key)
        if last is not None and last[0] == message and current - last[1] < STORAGE_WARN_INTERVAL_SECONDS:
            return
        self._storage_warned[key] = (message, current)
        from module.logger import logger
        logger.warning(message)

    def __deepcopy__(self, memo):
        """共享运行时宿主：持有脚本实例与调度存储，深拷贝复用同一实例。"""
        return self

    def attach(self, config):
        object.__setattr__(config, '_scheduler_runtime', self)
        object.__setattr__(config, '_scheduler_overrides', self.overlay)
        for key, value in self.overlay.items():
            object.__setattr__(config, key, value)

    def next_task(self):
        self.attach(self.script.config)
        return self.oil_control.select()

    def task_finished(self, task, success):
        self.oil_control.task_finished(task, success)
