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
            path = cam.capture(gp.GP_CAPTURE_IMAGE)
            # RAW+JPEG 时 capture() 只回 JPG，RAW 兄弟文件不出现在返回值里，
            # 也不会补发 FILE_ADDED 事件。用 file_get_info 去卡上确认要 18.8s
            # （会触发整目录扫描），所以改为顺手读一下 imagequality 推断——
            # 它就在同一次 get_config 里，几乎免费。
            raw = False
            try:
                q = cam.get_config().get_child_by_name("imagequality").get_value()
                raw = "NEF" in str(q).upper()
            except gp.GPhoto2Error:
                pass
            return {"folder": path.folder, "name": path.name, "raw_pair": raw}

        info = worker.submit(job, timeout=90.0)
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
            "planned": s.planned,
            "next_in": remain,
            "started_at": s.started_at,
            "finish_eta": s.finish_eta,
            "last_error": s.last_error,
            "recent": [vars(x) for x in s.shots[-12:]],
        }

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

        next_at = time.monotonic()
        s.next_at = next_at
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
                r = capture(self._worker, resume_lv=False, thumbnail=False)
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
        if lv_was and not self._stop.is_set():
            try:
                ops.start_liveview(self._worker)
            except Exception:       # noqa: BLE001
                pass
