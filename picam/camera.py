"""相机工作线程。

libgphoto2 的 camera handle **不是线程安全的**，所有操作必须串行化到本模块
的单一线程。外部只能通过 submit() 投递命令，绝不直接碰 gp.Camera。

实测行为依据见 docs/hardware-findings.md。
"""
from __future__ import annotations

import fcntl
import logging
import os
import queue
import threading
import time
from contextlib import contextmanager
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

# ---------- 卡死自救 ----------
#
# libgphoto2 里没有任何超时。机身若一直回"忙"，`trigger_capture` 会在驱动内部
# **无限轮询**：实测一次卡了 15 分钟仍在轮询（内核栈停在 hrtimer_nanosleep，
# 每秒约 28 次自愿上下文切换，说明机身一直在正常应答"忙"，不是掉线）。而
# Python 无法中断阻塞在 C 调用里的线程，`submit()` 的超时只能让调用方放弃，
# 于是相机线程被永久独占、整个服务失能，只能重启进程。
#
# 唯一能从外部打断它的办法：对 USB 设备下发一次 USBDEVFS_RESET，让那次传输
# 失败。实测调用会在 **0.21s** 内以 `-7 I/O problem` 返回（-7 已在 FATAL_CODES
# 里，因此会顺着既有的掉线逻辑重连），随后第一次 init 就成功，立刻能继续拍。
# 见 docs/hardware-findings.md 3.20。
USBDEVFS_RESET = ord("U") << 8 | 20

# 一次调用超出自己的预算这么久还没回来，就认定它卡在驱动里了，动手复位。
# 给足余量：连接后第一张实测要 20s，正常的慢操作不该被误伤。
WEDGE_GRACE = 15.0

# 同一次卡死最多复位这么多次。救不回来就不再折腾，退回"卡死"状态让人来处理
WEDGE_MAX_TRIES = 3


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
    # 调用方愿意等多久。看门狗据此判断"这次调用是不是已经不正常了"，
    # 所以必须是作业自己的预算，不能用一个全局常量——首张 60s、稳态 8s
    budget: float = field(compare=False, default=30.0)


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
        # 相机的 USB 端口路径（形如 'usb:001,008'），连上时记下来。卡死自救要靠
        # 它算出设备节点，而那时相机线程正卡着，不能再去问 libgphoto2 要
        self._port_path: str | None = None
        # 相机线程当前正在做的事：(名称, 开始时刻, 预算秒)。None 表示空闲。
        # 由相机线程写、看门狗线程读；单次赋值是原子的，不额外加锁
        self._inflight: tuple[str, float, float] | None = None
        self._wedge_tries = 0
        self._watchdog: threading.Thread | None = None
        # 相机是否已连上。submit 用它做快速失败：断开期间主循环在重连退避里，
        # 根本不会去消费队列，投进去的作业只能干等到超时
        self._connected = threading.Event()
        # force_reconnect 的握手：调用方置位，相机线程看到就拆掉会话；
        # 计数器每成功连上一次 +1，调用方靠它区分"新会话"与"还没断的旧会话"
        self._reconnect_req = False
        self._conn_gen = 0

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
        # 看门狗必须是**独立线程**：它要救的正是相机线程，跟它同线程就一起卡死了
        self._watchdog = threading.Thread(
            target=self._watchdog_loop, name="camera-watchdog", daemon=True)
        self._watchdog.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put(None)
        if self._thread:
            self._thread.join(timeout=10)
        if self._watchdog:
            self._watchdog.join(timeout=5)

    # ---------- 卡死自救 ----------

    @contextmanager
    def _activity(self, name: str, budget: float):
        """标记"相机线程正在做一次可能阻塞的驱动调用"，供看门狗判断。"""
        self._inflight = (name, time.monotonic(), budget)
        try:
            yield
        finally:
            self._inflight = None

    def _usb_node(self) -> str | None:
        """把 'usb:001,008' 换成 /dev/bus/usb/001/008。"""
        p = self._port_path
        if not p or not p.startswith("usb:"):
            return None
        try:
            bus, dev = p[4:].split(",")
            return f"/dev/bus/usb/{int(bus):03d}/{int(dev):03d}"
        except ValueError:
            return None

    def _break_wedge(self) -> bool:
        """对相机下发 USB 复位，把卡在驱动里的那次调用逼出来。"""
        node = self._usb_node()
        if node is None:
            log.error("拿不到相机的 USB 节点（port=%s），无法自救，只能重启进程",
                      self._port_path)
            return False
        try:
            fd = os.open(node, os.O_WRONLY)
        except OSError as e:
            # 节点属主是 root:plugdev，跑服务的用户要在 plugdev 组里
            log.error("打不开 %s（当前用户需在 plugdev 组）: %s", node, e)
            return False
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
            log.warning("已对 %s 下发 USB 复位，等待驱动把错误抛回相机线程", node)
            return True
        except OSError as e:
            log.error("USB 复位失败: %s", e)
            return False
        finally:
            os.close(fd)

    def _watchdog_loop(self) -> None:
        """盯着相机线程，发现它卡在驱动里就复位 USB 打断。

        判据是"这次调用已经超出它自己的预算 + WEDGE_GRACE"，而不是固定时长——
        首张要 60s、稳态只要 8s，用一个数会么误伤要么救得太晚。
        """
        # 重试计数按"哪一次调用"记，不按时间片记：复位后要等 10s 看效果，若这
        # 期间调用解开、新的调用又开始，只看空闲窗口会漏掉归零，下一次真卡死时
        # 就只剩不到 MAX_TRIES 次机会了。用 started 时刻区分是不是同一次调用。
        acted_on: float | None = None
        while not self._stop.wait(1.0):
            cur = self._inflight
            if cur is None:
                acted_on = None
                self._wedge_tries = 0
                continue
            name, started, budget = cur
            if started != acted_on:
                acted_on = started
                self._wedge_tries = 0
            waited = time.monotonic() - started
            if waited < budget + WEDGE_GRACE:
                continue
            if self._wedge_tries >= WEDGE_MAX_TRIES:
                continue
            self._wedge_tries += 1
            log.error("「%s」已在驱动里卡了 %.0fs（预算 %.0fs），"
                      "第 %d/%d 次尝试用 USB 复位打断它",
                      name, waited, budget, self._wedge_tries, WEDGE_MAX_TRIES)
            if self._break_wedge():
                # 复位后驱动要一小会儿才把 -7 抛回相机线程（实测 0.21s）。
                # 等一等再判断，别在同一次卡死上连着轰
                self._stop.wait(10.0)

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
        job = _Job(priority=priority, seq=seq, fn=fn, budget=timeout)
        self._q.put(job)
        if not job.done.wait(timeout):
            # 超时**不代表**那次调用已经结束。libgphoto2 内部没有超时，卡住的
            # 调用还占着相机线程；而 Python 无法中断一个阻塞在 C 调用里的线程，
            # 所以这里没法"取消"它，只能如实记录状态。
            #
            # 后果是级联的：相机线程被独占 -> 队列不再被消费 -> 之后每个作业都
            # 只能等到自己超时。实测踩到过（cam.capture() 在机身缓冲满时永不
            # 返回；trigger_capture 在机身一直报"忙"时同样永不返回），表现是所有
            # 操作都报"相机操作超时"。
            #
            # 现在有看门狗兜底：它会复位 USB 把卡住的调用打断，随后自动重连
            # （见 _watchdog_loop）。这里仍保留"卡死"标记——复位也救不回来时
            # 得有个明确状态，而不是让人对着一堆通用超时猜原因。
            self._timeouts += 1
            if self._timeouts >= self.STUCK_AFTER:
                self._stuck = True
                self._set_state(
                    error="相机线程卡死（某次操作在驱动内部无法返回），正在尝试自动恢复")
                log.error("连续 %d 次超时，相机线程很可能已卡死在驱动调用里；"
                          "Python 无法中断它，看门狗将尝试复位 USB", self._timeouts)
            raise TimeoutError("相机操作超时")
        if job.error:
            raise job.error
        # 有作业正常返回，说明线程还活着。卡死标记也一并解除——否则自愈之后
        # 状态还挂着"已卡死"，延时任务会照着它把自己判死
        self._timeouts = 0
        if self._stuck:
            self._stuck = False
            self._set_state(error=None)
            log.warning("相机线程已恢复正常")
        return job.result

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            s = dict(self.state)
        s["stuck"] = self._stuck
        return s

    def force_reconnect(self, timeout: float = 60.0) -> bool:
        """把相机会话整个拆掉重建（exit + init），返回是否重新连上。

        机身会陷入一种"半死"状态：会话还在，`get_config`、`wait_for_event` 全
        正常，唯独每次 `trigger_capture` 都回 -1，一张也不接。USB 复位之后尤其
        如此——复位把设备侧的 PTP 会话作废了，而我们手上的 handle 对此一无所知，
        于是没有任何一次调用报致命错误，掉线逻辑永远不会被触发。实测这样跑了
        80 秒连丢 46 张、中途排空 3 次事件全无效，taken 一张没涨。
        排空事件治不了它（那治的是 -110 那种"上次 I/O 没取走"），实测唯一有效
        的是重建会话：exit 之后第一次 init 就成功，紧接着立刻能拍。见 3.20。
        """
        def job(cam: gp.Camera) -> None:
            # 这里只打标记。真正的 exit 必须等作业返回后由相机线程自己做——
            # 在作业里 exit 掉，_exec 手上的 cam 就成了野指针
            self._reconnect_req = True

        gen = self._conn_gen
        self.submit(job, timeout=10.0)
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self._stop.is_set():
            if self._conn_gen != gen and self._connected.is_set():
                return True
            self._stop.wait(0.5)
        return False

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
        cam = None
        try:
            cam = gp.Camera()
            cam.init()
            model = cam.get_abilities().model
            # 端口路径要趁现在记下来：卡死时相机线程正堵着，那会儿再去问
            # libgphoto2 只会跟着一起卡住
            try:
                self._port_path = cam.get_port_info().get_path()
            except Exception:       # noqa: BLE001
                self._port_path = None
                log.warning("读不到相机端口路径，卡死时将无法自动复位 USB")
            self._camera = cam
            self._lv_active = False
            self._conn_gen += 1
            self._connected.set()
            self._set_state(connected=True, model=model, error=None,
                            lv_active=False)
            log.info("相机已连接: %s (%s)", model, self._port_path)
            return True
        except gp.GPhoto2Error as e:
            msg = str(e)
            if e.code == gp.GP_ERROR_IO_USB_CLAIM:
                msg += "（设备被其他进程占用）"
            self._connected.clear()
            self._set_state(connected=False, error=msg)
            try:
                if cam is not None:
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
                if self._reconnect_req:
                    # 作业已经返回，现在拆会话是安全的。退出 _pump 让 _run 重连
                    self._reconnect_req = False
                    log.warning("按请求重建相机会话")
                    self._disconnect()
                    return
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
            with self._activity("读电量", 15.0):
                w = self._camera.get_config().get_child_by_name("batterylevel")
            self._set_state(battery=w.get_value())
        except gp.GPhoto2Error as e:
            log.debug("读电量失败: %s", e)
            # 空闲时这是唯一还在碰相机的调用，掉线往往先由它撞上。不跟着走掉线
            # 逻辑的话，会话已死却要等下一个用户操作才被发现
            if e.code in FATAL_CODES:
                log.error("读电量撞上致命错误 %s，将重连", e)
                self._set_state(error=str(e))
                self._disconnect()

    def _exec(self, job: _Job) -> None:
        try:
            with self._activity("相机作业", job.budget):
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
            with self._activity("预览取帧", 15.0):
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
