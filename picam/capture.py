"""拍照与延时任务。

拍摄序列采用可靠优先策略：停 LV -> 拍 -> 重开 LV。实测 Nikon 在 LV 开启时
直接拍会打断 LV，交给驱动自行恢复不可靠，尤其延时跑几小时时。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import gphoto2 as gp

from . import ops
from .camera import CameraWorker

log = logging.getLogger(__name__)

# 只存相机 SD 卡（需求确定）。Internal RAM 会让文件不落卡
CAPTURE_TARGET_CARD = "Memory card"

# 拍摄路径的实测速率（D7200 + JPEG Fine + USB2.0）：
#   cam.capture()          1.3s/张，且**缓冲满时会永久阻塞**（见下）
#   trigger_capture + 事件  0.5s/张，缓冲满时返回 -1 而不是卡住
# 0.8s 间隔实测 45 秒内触发 57 张、落盘 57 张，1:1 不丢；0.5s 间隔会触发 71 张
# 只落盘 53 张（机身缓冲吃不消，多出来的被丢掉）。所以低于这个值不保证不丢。
MIN_SAFE_INTERVAL = 0.8

# 触发后等 FILE_ADDED 的上限。稳态下 0.5s 就来，给足余量应对写卡波动。
TRIGGER_EVENT_TIMEOUT = 8.0

# 连接后的第一张要 ~20s（docs/hardware-findings.md 3.11 记着，实测 20.3s），
# 原因未完全查清。这段时间 trigger_capture 本身就不返回，所以第一张的超时必须
# 给得比它宽——否则会误判成"线程卡死"（实测按 18s 设，第一张必然三连超时）。
FIRST_SHOT_TIMEOUT = 60.0

# 撞上"线程卡死"后，等看门狗复位 USB 并重连的上限。跑几百张的长任务不该为
# 机身一次抽风整个作废，所以先等自愈；实测复位后 0.21s 解开、第一次 init 就
# 成功，给到 120s 是留足重连退避（最长一轮 30s）的余量。
RECOVER_WAIT = 120.0

# 连丢多少张就升一级处理。连续丢帧有三种成因，处理方式完全不同，而返回值
# 都是 -1，从外面分不开，只能按"连丢了多少张"逐级加码：
#   缓冲满         —— 会自愈，丢一两张就缓过来，什么都不用做；
#   上次 I/O 没取走 —— 不会自愈（见 3.17），排空事件能治；
#   会话已作废     —— 排空也没用，只有重建会话能治（见 3.20）；
#   机身真的不干了 —— 上面都试过还是不接，就别再空转了，停下来说清楚。
DRAIN_AFTER_DROPS = 3
RECONNECT_AFTER_DROPS = 9
GIVEUP_AFTER_DROPS = 30


def drain_events_inline(cam: gp.Camera, max_s: float = 6.0) -> int:
    """排空机身事件队列。已在相机线程内时用这个，别再 submit（会自锁）。"""
    n = 0
    end = time.monotonic() + max_s
    while time.monotonic() < end:
        ev_type, _ = cam.wait_for_event(300)
        if ev_type == gp.GP_EVENT_TIMEOUT:
            break
        n += 1
    return n


def _trigger_and_wait(cam: gp.Camera, wait_s: float) -> dict[str, str] | None:
    """按快门并等机身报出文件。返回 None 表示这张没成（缓冲满或没等到事件）。

    **只能用这条路径拍照，不要用 `cam.capture()`。** `cam.capture()` 会在库内部
    等到文件就绪才返回，机身缓冲满时它**永远不返回**——libgphoto2 里没有超时，
    submit() 的超时只能让调用方放弃，管不了已经进到 C 库里的那次调用。于是整个
    worker 线程被独占，服务全面失能，只能重启进程（实测两次：0.1s 间隔那次卡在
    第 50 张，2s 间隔那次卡在第 225 张——**长间隔一样会中招，只是更晚**）。
    `trigger_capture` 只是按下快门就返回，缓冲满时报 -1，是个能恢复的错误。
    """
    try:
        cam.trigger_capture()
    except gp.GPhoto2Error as e:
        # -1 在这里就是"机身缓冲满了，这张不接"。不是会话故障，下一轮还能拍
        if e.code == gp.GP_ERROR:
            return None
        raise

    # 等机身报文件落盘。同一次触发可能先来若干别的事件，要一直读到 FILE_ADDED
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        remain_ms = max(1, int((deadline - time.monotonic()) * 1000))
        ev_type, data = cam.wait_for_event(remain_ms)
        if ev_type == gp.GP_EVENT_FILE_ADDED:
            return {"folder": data.folder, "name": data.name}
        if ev_type == gp.GP_EVENT_TIMEOUT:
            break
    return None


def ensure_capture_target(worker: CameraWorker,
                          target: str = CAPTURE_TARGET_CARD) -> str:
    """确保存储目标正确。

    相机上残留的 Internal RAM 会导致照片不写入 SD 卡。
    """
    def job(cam: gp.Camera) -> str:
        cfg = cam.get_config()
        w = cfg.get_child_by_name("capturetarget")
        cur = w.get_value()
        if cur == target:
            return cur
        choices = [w.get_choice(i) for i in range(w.count_choices())]
        if target not in choices:
            raise ValueError(f"capturetarget 不支持 {target!r}，可用: {choices}")
        w.set_value(target)
        cam.set_config(cfg)
        log.info("capturetarget: %s -> %s", cur, target)
        return target

    return worker.submit(job)


@dataclass
class Shot:
    seq: int
    at: str
    path: str | None = None
    error: str | None = None


def capture(worker: CameraWorker, *, resume_lv: bool | None = None,
            thumbnail: bool = True) -> dict[str, Any]:
    """拍一张。照片留在相机卡上，只把缩略图取回来做即时确认。

    resume_lv=None 表示沿用当前 LV 状态：拍前若 LV 开着，拍完自动重开。
    """
    was_lv = worker.snapshot()["lv_active"]
    if resume_lv is None:
        resume_lv = was_lv

    if was_lv:
        ops.stop_liveview(worker)
        time.sleep(0.4)         # 等反光镜落下

    try:
        def job(cam: gp.Camera) -> dict[str, Any]:
            info = _trigger_and_wait(cam, FIRST_SHOT_TIMEOUT)
            if info is None:
                # 单张拍摄里 -1/没等到事件不该直接失败：实测新会话的第一次
                # trigger 常常返回 -1（机身还没进入可拍状态），紧接着再按就好。
                # 连拍路径不重试，那边靠 dropped 计数表达，这边只有一张，
                # 让用户对着"拍照失败"重按不如自己补一次。
                #
                # 重试只给稳态额度（8s），**不能再给一次 60s**：那样单个作业
                # 最坏要 60+2+60=122s，超过了下面 submit 的等待上限，于是
                # submit 先放弃、连续超时又被卡死检测误判成"线程卡死"——线程
                # 其实好好的，只是还在等第二次事件（实测踩到，py-spy 显示栈
                # 停在 wait_for_event 而不是驱动里）。60s 是留给"连接后第一张"
                # 的，第一次触发既然已经花过这笔时间，第二次没有理由再要一遍。
                drain_events_inline(cam, 2.0)
                info = _trigger_and_wait(cam, TRIGGER_EVENT_TIMEOUT)
            if info is None:
                raise TimeoutError("按下快门后机身没报出文件，可能缓冲已满")
            # RAW+JPEG 时触发事件只报 JPG，RAW 兄弟文件不出现在事件里，
            # 也不会补发 FILE_ADDED。用 file_get_info 去卡上确认要 18.8s
            # （会触发整目录扫描），所以改为顺手读一下 imagequality 推断。
            raw = False
            try:
                q = cam.get_config().get_child_by_name("imagequality").get_value()
                raw = "NEF" in str(q).upper()
            except gp.GPhoto2Error:
                pass
            return {**info, "raw_pair": raw}

        # 作业内部最坏耗时：首触发 60s + 排空 2s + 重试 8s，外加 get_config 等
        # 杂项。submit 的上限必须**大于**它，否则调用方会在线程还在正常干活时
        # 就判超时，连着几次就被卡死检测误判（实测踩过）。
        budget = FIRST_SHOT_TIMEOUT + 2.0 + TRIGGER_EVENT_TIMEOUT + 30.0
        try:
            info = worker.submit(job, timeout=budget)
        except gp.GPhoto2Error as e:
            # -110：机身还惦记着上一次没取走的 I/O（多半是上一个连拍任务留下的），
            # 不排空就永远失败。排一次再试一遍，这条路径下值得多花这 4 秒。
            # 常量名叫 CAMERA_BUSY，但机身给的文字是 "I/O in progress"。
            if e.code != gp.GP_ERROR_CAMERA_BUSY:
                raise
            log.info("拍照撞上 -110，排空事件后重试")
            drain_events(worker, max_s=4.0)
            info = worker.submit(job, timeout=budget)

        result: dict[str, Any] = {
            "path": f"{info['folder']}/{info['name']}",
            "folder": info["folder"],
            "name": info["name"],
            "raw_pair": info["raw_pair"],
            "at": datetime.now().isoformat(timespec="seconds"),
        }

        if thumbnail:
            try:
                result["thumbnail"] = _fetch_thumbnail(
                    worker, info["folder"], info["name"])
            except gp.GPhoto2Error as e:
                log.warning("取缩略图失败: %s", e)
                result["thumbnail"] = None
        return result
    finally:
        if resume_lv:
            try:
                ops.start_liveview(worker)
            except Exception as e:      # noqa: BLE001
                log.warning("拍照后重开 LV 失败: %s", e)


# ---------- 连拍 ----------


def drain_events(worker: CameraWorker, max_s: float = 6.0) -> int:
    """把机身事件队列里的陈旧事件排空，返回排掉的个数。

    上一次任务被中断（abort、超时、异常）时，已经触发但没被取走的事件会留在
    队列里，机身因此一直处于"上一次 I/O 还没完"的状态：下一次 trigger_capture
    直接报 -110 I/O in progress 或 -1，且**不会自愈**（实测连试 60 秒全失败）。
    开跑前排空一次就好了（实测排掉 4 个事件后连拍 8/8 成功）。
    """
    def job(cam: gp.Camera) -> int:
        return drain_events_inline(cam, max_s)

    return worker.submit(job, timeout=max_s + 10.0)


def capture_fast(worker: CameraWorker, *, first: bool = False
                 ) -> dict[str, Any] | None:
    """连拍用的快速拍摄路径。返回 None 表示这一张机身没接（缓冲满）。

    first=True 用于任务的第一张：连接后首张实测要 ~20s，超时要放宽，否则会被
    误判成线程卡死。

    与 capture() 的区别是**不读 imagequality**：那次 get_config 实测要 0.5s，
    占了单张耗时的三分之一。连拍前读一次就够了，画质不会在任务中途自己变。
    实测 1.3s/张 -> 0.5s/张。
    """
    wait_s = FIRST_SHOT_TIMEOUT if first else TRIGGER_EVENT_TIMEOUT

    def job(cam: gp.Camera) -> dict[str, Any] | None:
        return _trigger_and_wait(cam, wait_s)

    info = worker.submit(job, timeout=wait_s + 20.0)
    if info is None:
        return None
    return {
        "path": f"{info['folder']}/{info['name']}",
        "folder": info["folder"],
        "name": info["name"],
        "at": datetime.now().isoformat(timespec="seconds"),
    }


def _reads_raw(worker: CameraWorker) -> bool:
    """当前画质是否会同时产出 RAW。连拍前读一次，循环里不再读。"""
    def job(cam: gp.Camera) -> bool:
        q = cam.get_config().get_child_by_name("imagequality").get_value()
        return "NEF" in str(q).upper()

    return worker.submit(job)


def _fetch_thumbnail(worker: CameraWorker, folder: str, name: str) -> bytes:
    def job(cam: gp.Camera) -> bytes:
        cf = cam.file_get(folder, name, gp.GP_FILE_TYPE_PREVIEW)
        # CameraFile 必须存活到拷贝完成
        data = bytes(cf.get_data_and_size())
        del cf
        return data

    return worker.submit(job, timeout=60.0)


# ---------- 延时任务 ----------

@dataclass
class TimelapseConfig:
    interval: float                 # 秒
    count: int | None = None        # 总张数；None 表示按 duration
    duration: float | None = None   # 秒；与 count 二选一
    start_at: float | None = None   # monotonic 起拍时刻；None 表示立即


@dataclass
class TimelapseState:
    running: bool = False
    paused: bool = False
    taken: int = 0
    dropped: int = 0                # 机身缓冲满、没接下来的张数
    planned: int | None = None
    next_at: float | None = None
    started_at: str | None = None
    finish_eta: str | None = None
    last_error: str | None = None
    shots: list[Shot] = field(default_factory=list)


class Timelapse:
    """延时拍摄调度器。

    投递到同一个 CameraWorker 队列，因此与手动操作天然互斥，不会并发碰相机。
    小时级场景，任务只存内存（需求确定，不做断电续拍）。
    """

    MAX_SHOT_LOG = 500          # 只保留最近若干条，避免长跑吃内存

    def __init__(self, worker: CameraWorker, gallery: Any = None) -> None:
        self._worker = worker
        self._gallery = gallery
        self._cfg: TimelapseConfig | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._lock = threading.Lock()
        self.state = TimelapseState()

    def start(self, cfg: TimelapseConfig) -> TimelapseState:
        with self._lock:
            if self.state.running:
                raise RuntimeError("延时任务已在运行")
            if cfg.interval <= 0:
                raise ValueError("间隔必须大于 0")
            # 比机身能力还短的间隔没有意义：多出来的触发会被丢掉，而用户看到的
            # 是"设了 0.1s 却按 0.5s 在拍"。与其让人以为坏了，不如直接说清楚。
            if cfg.interval < MIN_SAFE_INTERVAL:
                raise ValueError(
                    f"间隔太短。本机实测最快约 {MIN_SAFE_INTERVAL}s/张"
                    f"（JPEG Fine），再短机身缓冲跟不上会丢帧")
            planned = cfg.count
            if planned is None and cfg.duration:
                planned = max(1, int(cfg.duration // cfg.interval))
            if planned is None:
                raise ValueError("需指定总张数或总时长")

            self._cfg = cfg
            self._stop.clear()
            self._pause.clear()
            self.state = TimelapseState(
                running=True, planned=planned,
                started_at=datetime.now().isoformat(timespec="seconds"),
            )
            self._thread = threading.Thread(
                target=self._run, name="timelapse", daemon=True)
            self._thread.start()
            return self.state

    def pause(self) -> None:
        self._pause.set()
        self.state.paused = True

    def resume(self) -> None:
        self._pause.clear()
        self.state.paused = False

    def abort(self) -> None:
        self._stop.set()
        self._pause.clear()
        if self._thread:
            self._thread.join(timeout=15)

    def snapshot(self) -> dict[str, Any]:
        s = self.state
        remain = None
        if s.next_at is not None:
            remain = max(0.0, round(s.next_at - time.monotonic(), 1))
        return {
            "running": s.running,
            "paused": s.paused,
            "taken": s.taken,
            "dropped": s.dropped,
            "planned": s.planned,
            "next_in": remain,
            "started_at": s.started_at,
            "finish_eta": s.finish_eta,
            "last_error": s.last_error,
            "recent": [vars(x) for x in s.shots[-12:]],
        }

    def _wait_recover(self, max_s: float) -> bool:
        """等相机线程自愈（看门狗复位 USB -> 重连）。返回是否等到了。"""
        end = time.monotonic() + max_s
        while time.monotonic() < end and not self._stop.is_set():
            st = self._worker.snapshot()
            if st.get("connected") and not st.get("stuck"):
                return True
            self._stop.wait(2.0)
        return False

    def _run(self) -> None:
        cfg = self._cfg
        assert cfg is not None
        s = self.state

        if cfg.start_at:
            while not self._stop.is_set() and time.monotonic() < cfg.start_at:
                self._stop.wait(min(1.0, cfg.start_at - time.monotonic()))

        # 延时期间保持 LV 关闭：每张都要停 LV，开着只是徒增开销与发热
        lv_was = self._worker.snapshot()["lv_active"]
        if lv_was:
            ops.stop_liveview(self._worker)

        try:
            ensure_capture_target(self._worker)
        except Exception as e:      # noqa: BLE001
            s.last_error = f"设置存储目标失败: {e}"
            log.error("%s", s.last_error)

        # 画质在任务中途不会自己变，开跑前读一次即可。放在循环里每张读一次实测
        # 要多花 0.5s（占单张耗时的三分之一），是原来 2s/张的主要成本之一。
        raw_pair = False
        try:
            raw_pair = _reads_raw(self._worker)
        except Exception as e:      # noqa: BLE001
            log.warning("读画质失败，按纯 JPEG 处理: %s", e)

        # 所有间隔都走同一条拍摄路径。原先按 2s 分成快/慢两路，慢路用
        # cam.capture()，结果同一个坑要修两遍——修了快路，慢路照样在第 225 张
        # 卡死在驱动里（见 docs 3.16）。路径只留一条就没有"漏改一边"的余地。
        try:
            n = drain_events(self._worker)
            if n:
                log.info("排空了 %d 个陈旧事件", n)
        except Exception as e:      # noqa: BLE001
            log.warning("排空事件失败: %s", e)

        next_at = time.monotonic()
        s.next_at = next_at
        consec_drop = 0
        eta = datetime.now() + timedelta(seconds=cfg.interval * (s.planned or 0))
        s.finish_eta = eta.isoformat(timespec="seconds")

        while not self._stop.is_set():
            if s.planned is not None and s.taken >= s.planned:
                break

            while self._pause.is_set() and not self._stop.is_set():
                self._stop.wait(0.3)
                next_at = time.monotonic()      # 恢复后立即拍下一张
                s.next_at = next_at
            if self._stop.is_set():
                break

            wait = next_at - time.monotonic()
            if wait > 0:
                self._stop.wait(wait)
                continue

            seq = s.taken + 1
            shot = Shot(seq=seq, at=datetime.now().isoformat(timespec="seconds"))
            try:
                r = capture_fast(self._worker, first=(s.taken == 0))
                if r is None:
                    # 这一张机身没接。成因见 DRAIN_AFTER_DROPS 上面那段：三种
                    # 情况返回值都是 -1，分不开，所以按连丢张数逐级加码。
                    # 光排空是不够的——实测 USB 复位之后连丢 46 张、期间排空 3
                    # 次全无效，taken 一张没涨，而界面还在说"间隔偏短"，把人往
                    # 完全错误的方向引。那种状态只有重建会话能解开。
                    s.dropped += 1
                    consec_drop += 1
                    if consec_drop >= GIVEUP_AFTER_DROPS:
                        s.last_error = (f"机身连续 {consec_drop} 张没接，"
                                        f"排空事件与重建会话都无效，任务已停止")
                        log.error("%s", s.last_error)
                        break
                    if consec_drop % RECONNECT_AFTER_DROPS == 0:
                        ok = False
                        try:
                            ok = self._worker.force_reconnect()
                        except Exception as e:      # noqa: BLE001
                            log.warning("重建会话失败: %s", e)
                        log.warning("连丢 %d 张，重建相机会话%s",
                                    consec_drop, "成功" if ok else "失败")
                        s.last_error = (f"机身连续 {consec_drop} 张没接，"
                                        f"已重建相机会话")
                    elif consec_drop % DRAIN_AFTER_DROPS == 0:
                        try:
                            n = drain_events(self._worker, max_s=4.0)
                            log.info("连丢 %d 张，排空 %d 个事件后重试",
                                     consec_drop, n)
                        except Exception:       # noqa: BLE001
                            pass
                        s.last_error = (f"机身连续 {consec_drop} 张没接，"
                                        f"已排空事件重试")
                    else:
                        s.last_error = (f"机身跟不上，已丢 {s.dropped} 张"
                                        f"（间隔 {cfg.interval:.1f}s 偏短）")
                    next_at += cfg.interval
                    continue
                consec_drop = 0
                r["raw_pair"] = raw_pair
                shot.path = r["path"]
                s.taken = seq
                s.last_error = None
                if self._gallery is not None:
                    self._gallery.add(r["folder"], r["name"], r["at"],
                                      source="timelapse",
                                      raw_pair=r.get("raw_pair", False))
            except Exception as e:      # noqa: BLE001
                shot.error = str(e)
                s.last_error = str(e)
                log.error("第 %d 张失败: %s", seq, e)
                # 相机线程卡死时干等重试没有意义——每次都只是再等一个超时。
                # 但现在 CameraWorker 有看门狗会复位 USB 把卡住的调用打断并
                # 重连（见 camera._watchdog_loop），所以先给它一段时间自愈：
                # 救回来就接着拍，几百张的任务不该为机身一次抽风整个作废。
                if self._worker.snapshot().get("stuck"):
                    if self._wait_recover(RECOVER_WAIT):
                        log.warning("相机已自动恢复，任务继续")
                        # 被打断的那次拍摄多半在机身里留了未取事件，不排空
                        # 下一张会一直报 -110（见 3.17）
                        try:
                            drain_events(self._worker, max_s=4.0)
                        except Exception:       # noqa: BLE001
                            pass
                        s.last_error = None
                        s.shots.append(shot)
                        next_at = time.monotonic()
                        continue
                    s.last_error = ("相机线程卡死且自动恢复失败，任务已停止。"
                                    "请重启服务后再继续")
                    log.error("相机线程卡死且自动恢复失败，终止延时任务")
                    s.shots.append(shot)
                    break
                # -110 表示机身还惦记着上一次没取走的 I/O，且**不会自愈**——
                # 干等着重试可以失败到天荒地老（实测连续 20 次全是 -110）。
                # 唯一的解法是把事件排空，所以撞上就立刻排一次再继续。
                if isinstance(e, gp.GPhoto2Error) and e.code == gp.GP_ERROR_CAMERA_BUSY:
                    try:
                        n = drain_events(self._worker, max_s=4.0)
                        log.info("撞上 -110，排空 %d 个事件后重试", n)
                    except Exception:       # noqa: BLE001
                        pass
                # 相机可能正在重连，等一拍再继续，不放弃整个任务
                self._stop.wait(2.0)

            s.shots.append(shot)
            if len(s.shots) > self.MAX_SHOT_LOG:
                del s.shots[:-self.MAX_SHOT_LOG]

            next_at += cfg.interval
            # 若拍摄比间隔还慢（RAW 写卡慢/重连），跳过已错过的时刻避免堆积
            now = time.monotonic()
            if next_at < now:
                missed = int((now - next_at) // cfg.interval) + 1
                next_at += missed * cfg.interval
            s.next_at = next_at

        s.running = False
        s.paused = False
        s.next_at = None
        # 可能还有触发了没取走的事件。留着会让下一次拍照报 -110（无论下次走哪条
        # 路径），所以收尾时排空一次——正常跑完与被 abort 都要做。
        try:
            drain_events(self._worker, max_s=4.0)
        except Exception:       # noqa: BLE001
            pass
        if lv_was and not self._stop.is_set():
            try:
                ops.start_liveview(self._worker)
            except Exception:       # noqa: BLE001
                pass
