"""被动截图通道：游戏线程只投递图像，后台编码，父进程分发最新帧。"""
import base64
import io
import queue
import threading
from datetime import datetime
from typing import Callable


class PreviewHub:
    """运行预览截图广播中心。

    每实例只保留最新一帧，订阅者通过通知取最新值，不累积视频队列。

    Attributes:
        frames: 各实例最新帧数据缓存映射。
        listeners: 订阅监听器回调集合。
        lock: 互斥锁。
    """

    def __init__(self):
        """初始化预览截图广播中心。"""
        self.frames = {}
        self.listeners = set()
        self._watchers: dict[str, set[object]] = {}
        self._demand_listeners: set[Callable[[str, bool], None]] = set()
        self.lock = threading.Lock()

    def publish(self, instance: str, frame: dict):
        """发布并更新指定实例的最新一帧截图。

        Args:
            instance: 实例名称。
            frame: 包含时间戳与 Base64 图像数据的帧字典。
        """
        with self.lock:
            self.frames[instance] = frame
            listeners = tuple(self.listeners)
        for listener in listeners:
            listener(instance)

    def get(self, instance: str) -> dict:
        """获取指定实例当前缓存的最新一帧截图。

        Args:
            instance: 实例名称。

        Returns:
            dict: 帧字典；若无缓存则返回空图占位字典。
        """
        with self.lock:
            return self.frames.get(instance, {'instance': instance, 'image': None, 'capturedAt': None})

    def discard(self, instance: str):
        """清除指定实例的预览帧缓存。

        Args:
            instance: 实例名称。
        """
        with self.lock:
            self.frames.pop(instance, None)

    def subscribe(self, listener: Callable[[str], None]):
        """注册新帧到达监听器。

        Args:
            listener: 接收实例名的回调函数。
        """
        with self.lock:
            self.listeners.add(listener)

    def unsubscribe(self, listener: Callable[[str], None]):
        """注销新帧到达监听器。

        Args:
            listener: 待注销的回调函数。
        """
        with self.lock:
            self.listeners.discard(listener)

    def watch(self, instance: str, token: object) -> None:
        """登记一个正在查看指定实例预览的订阅者。

        当某实例的预览观看者从 0 变为 1 时，通知需求监听器开启子进程编码。
        """
        if not instance:
            return
        notify = False
        with self.lock:
            watchers = self._watchers.setdefault(instance, set())
            was_empty = not watchers
            watchers.add(token)
            notify = was_empty and bool(watchers)
            demand_listeners = tuple(self._demand_listeners) if notify else ()
        if notify:
            for listener in demand_listeners:
                try:
                    listener(instance, True)
                except Exception:
                    pass

    def unwatch(self, instance: str, token: object) -> None:
        """注销一个正在查看指定实例预览的订阅者。

        当某实例已无任何预览观看者时，丢弃缓存帧并通知子进程暂停拷贝与编码。
        """
        if not instance:
            return
        notify = False
        with self.lock:
            watchers = self._watchers.get(instance)
            if not watchers or token not in watchers:
                return
            watchers.discard(token)
            if not watchers:
                self._watchers.pop(instance, None)
                self.frames.pop(instance, None)
                notify = True
            demand_listeners = tuple(self._demand_listeners) if notify else ()
        if notify:
            for listener in demand_listeners:
                try:
                    listener(instance, False)
                except Exception:
                    pass

    def has_watchers(self, instance: str) -> bool:
        """查询当前是否有前端正在订阅指定实例的实时预览。"""
        with self.lock:
            return bool(self._watchers.get(instance))

    def subscribe_demand(self, listener: Callable[[str, bool], None]) -> None:
        """注册预览需求变化监听器（接收 instance 与是否需要编码的布尔值）。"""
        with self.lock:
            self._demand_listeners.add(listener)

    def unsubscribe_demand(self, listener: Callable[[str, bool], None]) -> None:
        """注销预览需求变化监听器。"""
        with self.lock:
            self._demand_listeners.discard(listener)


hub = PreviewHub()
_images = None
_enabled_event = None


def initialize(instance: str, output: queue.Queue, task_sink: queue.Queue, run_id: str = None, enabled_event=None):
    """在运行子进程中安装输出通道，独立脚本无需初始化。

    启动后台 JPEG 编码工作线程，持续将主线程截图转换为 Web 友好的 Base64 数据。
    当提供 ``enabled_event`` 且未置位时，主线程跳过截图副本分配与编码，避免托盘或
    未查看预览时白白消耗内存与 CPU。

    Args:
        instance: 实例名称。
        output: 跨进程帧传输输出队列。
        task_sink: 任务事件状态输出队列。
        run_id: 可选的运行会话 ID。
        enabled_event: 可选的跨进程同步事件，仅在置位时执行预览帧拷贝与编码；
            为 None 时保持始终开启以兼容独立调用与测试。
    """
    from module.runtime.worker_events import initialize as initialize_events

    global _images, _enabled_event
    initialize_events(task_sink, run_id)
    _images = queue.Queue(maxsize=1)
    _enabled_event = enabled_event

    def encode():
        from PIL import Image
        while True:
            image, timestamp = _images.get()
            try:
                buffer = io.BytesIO()
                # 各后端在统一截图入口返回 RGB 图像。
                Image.fromarray(image).save(buffer, format='JPEG', quality=85)
                frame = {'instance': instance, 'capturedAt': timestamp, 'runId': run_id,
                         'image': 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode()}
                try:
                    output.put_nowait(frame)
                except queue.Full:
                    try:
                        output.get_nowait()
                    except queue.Empty:
                        pass
                    output.put_nowait(frame)
            except (OSError, EOFError, BrokenPipeError):
                return
            except (MemoryError, ValueError, queue.Full):
                # 预览丢帧不能中断实际任务或造成无界积压。
                continue

    threading.Thread(target=encode, daemon=True, name='preview-encoder').start()


def publish(image):
    """接收统一截图入口的结果，仅在存在预览订阅需求时复制并交给编码线程。

    避免后续游戏逻辑在图像上绘制调试标注产生画面污染；无人查看预览（如缩小到
    托盘或停留在日志/配置页）时直接跳过，不做图像副本分配与 JPEG 编码。

    Args:
        image: NumPy RGB 图像数组。
    """
    if _images is None:
        return
    enabled = _enabled_event
    if enabled is not None:
        try:
            if not enabled.is_set():
                return
        except (OSError, EOFError, BrokenPipeError):
            return
    try:
        frame = (image.copy(), datetime.now().isoformat())
    except MemoryError:
        # 预览副本分配失败只丢当前预览帧；游戏仍使用已经取得的原截图。
        return
    try:
        _images.put_nowait(frame)
    except queue.Full:
        try:
            _images.get_nowait()
        except queue.Empty:
            pass
        try:
            _images.put_nowait(frame)
        except queue.Full:
            pass


def set_task(command: str):
    """通过可靠的进程队列传递当前执行的任务边界。

    避免上层从非结构化的日志文字反向推测运行状态。

    Args:
        command: 当前执行的任务命令名称。
    """
    from module.runtime.worker_events import set_task as publish_task

    publish_task(command)
