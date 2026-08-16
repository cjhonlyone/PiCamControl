"""相机工作线程。

libgphoto2 的 camera handle **不是线程安全的**，所有操作必须串行化到本模块
的单一线程。外部只能通过 submit() 投递命令，绝不直接碰 gp.Camera。

实测行为依据见 docs/hardware-findings.md。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import gphoto2 as gp

log = logging.getLogger(__name__)

# 满速轮询时约 73% 是重复帧（实测 155 calls/s vs 41.6 fps 唯一帧），
# 按此频率轮询即可拿到几乎全部新帧，省下 3.7 倍 USB/CPU 开销
PREVIEW_POLL_HZ = 30.0

# 断线重连退避
RECONNECT_BACKOFF = [1, 2, 5, 10, 20, 30]

# 相机没连上时，submit 最多等这么久再放弃（等的是"正在连"的那一小段）
CONNECT_GRACE = 3.0

# 电量刷新间隔。读一次要走一趟 PTP，没必要跟着状态轮询走
BATTERY_POLL_S = 30.0

# 这些错误码代表会话已死，需要重连。
# 注意不含 -113 GP_ERROR_CAMERA_ERROR：它只表示"这条命令相机不干"（例如对焦
# 驱动到行程末端），会话本身是好的。实测把它当致命错误会导致每次撞到对焦
# 极限就重连一次，白丢 LV。真的死了的话，下一条命令会返回 IO 错误，届时再重连。
FATAL_CODES = {
    gp.GP_ERROR_IO,
    gp.GP_ERROR_IO_USB_CLAIM,
    gp.GP_ERROR_IO_USB_FIND,
    gp.GP_ERROR_TIMEOUT,
}


class CameraBusy(Exception):
    """相机忙且调用方不愿排队。"""


def _jpeg_dims(data: bytes) -> tuple[int, int] | None:
    """从 JPEG 头里读出宽高，不做解码。

    只为在状态里显示 LV 分辨率，失败就返回 None，不值得为此拖进 Pillow。
    """
    i = 2
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        # SOF0..SOF15，跳过 DHT(C4)/JPG(C8)/DAC(CC)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return (w, h) if w and h else None
        if seg_len < 2:
            return None
        i += 2 + seg_len
    return None


@dataclass(order=True)
class _Job:
    priority: int
    seq: int
    fn: Callable[[gp.Camera], Any] = field(compare=False)
    done: threading.Event = field(compare=False, default_factory=threading.Event)
    result: Any = field(compare=False, default=None)
    error: BaseException | None = field(compare=False, default=None)


# 优先级：数字小者先执行。预览帧最低，避免拖慢交互操作
PRIO_CONTROL = 0     # 对焦、参数、拍照
PRIO_PREVIEW = 10


class CameraWorker:
    """独占相机的工作线程。"""

    # 连续这么多次超时就认为相机线程卡死了。单次超时可能只是某个操作真的慢
    # （连接后第一张实测要 20s），连着几次全超时才说明线程根本没在消费队列。
    STUCK_AFTER = 3

    def __init__(self) -> None:
        self._q: queue.PriorityQueue[_Job | None] = queue.PriorityQueue()
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

        self._camera: gp.Camera | None = None
        self._lv_active = False
        # 连续超时计数与"线程已卡死"标记，见 submit() 里的说明
        self._timeouts = 0
        self._stuck = False
        # 相机是否已连上。submit 用它做快速失败：断开期间主循环在重连退避里，
        # 根本不会去消费队列，投进去的作业只能干等到超时
        self._connected = threading.Event()

        # 对外可读的状态快照
        self.state: dict[str, Any] = {
            "connected": False,
            "model": None,
            "error": None,
            "lv_active": False,
            "lv_resolution": None,
            "fps": 0.0,
            "battery": None,
            "af_center": None,          # 当前 AF 中心点（传感器坐标），用于放大后偏移计算
            "zoom_level": None,         # 当前放大档位字符串
        }
        self._state_lock = threading.Lock()

        # 最近一帧预览（bytes），由预览循环写入
        self._frame: bytes | None = None
        self._frame_seq = 0
        self._frame_cv = threading.Condition()

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="camera-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put(None)
        if self._thread:
            self._thread.join(timeout=10)

    # ---------- 对外接口 ----------

    def submit(self, fn: Callable[[gp.Camera], Any], *,
               priority: int = PRIO_CONTROL, timeout: float = 30.0) -> Any:
        """把一个操作投递到相机线程并等待结果。

        fn 会在相机线程内被调用，参数是活的 gp.Camera。

        相机没连上时直接抛 ConnectionError，不投队列：此时主循环卡在重连退避里
        （最长 30s 一轮），作业不会被消费，等下去只能等到 timeout。宽限
        CONNECT_GRACE 秒是为了照顾"服务刚起来、首帧连接还没完成"和短暂重连，
        这两种情况等一下就好，不该报错。
        """
        if not self._connected.wait(CONNECT_GRACE):
            err = self.snapshot().get("error")
            raise ConnectionError(f"相机未连接{f'：{err}' if err else ''}")

        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        job = _Job(priority=priority, seq=seq, fn=fn)
        self._q.put(job)
        if not job.done.wait(timeout):
            # 超时**不代表**那次调用已经结束。libgphoto2 内部没有超时，卡住的
            # 调用还占着相机线程；而 Python 无法中断一个阻塞在 C 调用里的线程，
            # 所以这里没法"取消"它，只能如实记录状态。
            #
            # 后果是级联的：相机线程被独占 -> 队列不再被消费 -> 之后每个作业都
            # 只能等到自己超时。实测踩到过（cam.capture() 在机身缓冲满时永不
            # 返回），表现是所有操作都报"相机操作超时"，只能重启服务。
            #
            # 真正的修复是不去调用会永久阻塞的 API（见 capture.capture_fast 用
            # trigger_capture 取代 capture）。这里只负责让症状可诊断：连续超时
            # 就把状态改成明确的"线程卡死"，而不是让人对着一堆通用超时猜原因。
            self._timeouts += 1
            if self._timeouts >= self.STUCK_AFTER:
                self._stuck = True
                self._set_state(
                    error="相机线程卡死（某次操作在驱动内部无法返回），需重启服务")
                log.error("连续 %d 次超时，相机线程很可能已卡死在驱动调用里；"
                          "Python 无法中断它，需重启进程", self._timeouts)
            raise TimeoutError("相机操作超时")
        if job.error:
            raise job.error
        self._timeouts = 0          # 有作业正常返回，说明线程还活着
        return job.result

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            s = dict(self.state)
        s["stuck"] = self._stuck
        return s

    def _set_state(self, **kw: Any) -> None:
        with self._state_lock:
            self.state.update(kw)

    # ---------- 预览帧 ----------

    def latest_frame(self, after_seq: int = -1, timeout: float = 5.0
                     ) -> tuple[bytes | None, int]:
        """取最新一帧。after_seq 用于阻塞等待新帧，避免重复推同一帧。"""
        deadline = time.monotonic() + timeout
        with self._frame_cv:
            while self._frame_seq <= after_seq:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return None, self._frame_seq
                self._frame_cv.wait(remain)
            return self._frame, self._frame_seq

    def _publish_frame(self, data: bytes) -> None:
        with self._frame_cv:
            self._frame = data
            self._frame_seq += 1
            self._frame_cv.notify_all()

    # ---------- 主循环 ----------

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            if self._camera is None:
                if not self._connect():
                    delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
                    attempt += 1
                    log.warning("相机连接失败，%s 秒后重试", delay)
                    self._stop.wait(delay)
                    continue
                attempt = 0

            self._pump()

        self._disconnect()

    def _connect(self) -> bool:
        try:
            cam = gp.Camera()
            cam.init()
            model = cam.get_abilities().model
            self._camera = cam
            self._lv_active = False
            self._connected.set()
            self._set_state(connected=True, model=model, error=None,
                            lv_active=False)
            log.info("相机已连接: %s", model)
            return True
        except gp.GPhoto2Error as e:
            msg = str(e)
            if e.code == gp.GP_ERROR_IO_USB_CLAIM:
                msg += "（设备被其他进程占用）"
            self._connected.clear()
            self._set_state(connected=False, error=msg)
            try:
                cam.exit()
            except Exception:
                pass
            return False

    def _disconnect(self) -> None:
        if self._camera is None:
            return
        self._connected.clear()
        try:
            if self._lv_active:
                self._set_cfg(self._camera, "viewfinder", 0)
        except Exception:
            pass
        try:
            self._camera.exit()
        except Exception:
            pass
        self._camera = None
        self._lv_active = False
        self._set_state(connected=False, lv_active=False)

    def _pump(self) -> None:
        """处理队列；LV 开启时按固定频率插入取帧。"""
        next_frame_at = 0.0
        next_battery_at = 0.0
        fps_window: list[float] = []

        while not self._stop.is_set() and self._camera is not None:
            now = time.monotonic()
            timeout = 0.2
            if self._lv_active:
                timeout = max(0.0, min(timeout, next_frame_at - now))

            job = None
            try:
                job = self._q.get(timeout=timeout)
            except queue.Empty:
                pass

            if job is None and self._stop.is_set():
                return

            if job is not None:
                self._exec(job)
                if self._camera is None:      # 执行中掉线
                    return
                continue

            # 空闲：LV 取帧
            if self._lv_active and time.monotonic() >= next_frame_at:
                next_frame_at = time.monotonic() + 1.0 / PREVIEW_POLL_HZ
                if self._grab_preview():
                    fps_window.append(time.monotonic())
                    cutoff = time.monotonic() - 2.0
                    fps_window = [t for t in fps_window if t >= cutoff]
                    if len(fps_window) > 1:
                        span = fps_window[-1] - fps_window[0]
                        if span > 0:
                            self._set_state(fps=round((len(fps_window) - 1) / span, 1))
            elif not self._lv_active:
                self._set_state(fps=0.0)

            # 空闲时顺手刷电量（LV 忙时也允许，一次 PTP 读很快）
            if time.monotonic() >= next_battery_at:
                next_battery_at = time.monotonic() + BATTERY_POLL_S
                self._refresh_battery()

    def _refresh_battery(self) -> None:
        try:
            w = self._camera.get_config().get_child_by_name("batterylevel")
            self._set_state(battery=w.get_value())
        except gp.GPhoto2Error as e:
            log.debug("读电量失败: %s", e)

    def _exec(self, job: _Job) -> None:
        try:
            job.result = job.fn(self._camera)
        except gp.GPhoto2Error as e:
            job.error = e
            if e.code in FATAL_CODES:
                log.error("致命相机错误 %s，将重连", e)
                self._set_state(error=str(e))
                self._disconnect()
        except BaseException as e:      # noqa: BLE001 - 传回调用方
            job.error = e
        finally:
            job.done.set()

    def _grab_preview(self) -> bool:
        try:
            cf = self._camera.capture_preview()
            # CameraFile 必须存活到拷贝完成，否则读到已释放内存
            data = bytes(cf.get_data_and_size())
            del cf
            if not data.startswith(b"\xff\xd8"):
                log.warning("预览帧不是合法 JPEG，丢弃")
                return False
            if self.state.get("lv_resolution") is None:
                dims = _jpeg_dims(data)
                if dims:
                    self._set_state(lv_resolution=f"{dims[0]}x{dims[1]}")
            self._publish_frame(data)
            return True
        except gp.GPhoto2Error as e:
            log.warning("预览取帧失败: %s", e)
            if e.code in FATAL_CODES:
                self._disconnect()
            else:
                # 非致命：关掉 LV 状态，等前端重新请求
                self._lv_active = False
                self._set_state(lv_active=False, error=str(e))
            return False

    # ---------- config 辅助（仅在相机线程内调用） ----------

    @staticmethod
    def _get_widget(cam: gp.Camera, name: str):
        return cam.get_config().get_child_by_name(name)

    @staticmethod
    def _set_cfg(cam: gp.Camera, name: str, value: Any,
                 force: bool = False) -> None:
        """写一个 config 项。

        force=True 时调用 set_changed()，用于 manualfocusdrive 这类
        连续下发相同值需要重复生效的 action（见 issue #135）。
        """
        cfg = cam.get_config()
        w = cfg.get_child_by_name(name)
        w.set_value(value)
        if force:
            w.set_changed(1)
        cam.set_config(cfg)
