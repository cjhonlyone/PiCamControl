"""FastAPI 服务。

仅局域网、无认证（需求确定）。所有相机操作都经 CameraWorker 串行化。
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import gphoto2 as gp
from fastapi import FastAPI, HTTPException
from fastapi.responses import (FileResponse, JSONResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import capture as cap
from . import ops
from .camera import CameraWorker
from .capture import Timelapse, TimelapseConfig
from .gallery import Gallery

log = logging.getLogger(__name__)

# 静态目录按包的位置定位，不依赖启动时的 cwd——否则换个目录起 uvicorn 就 404
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
BOUNDARY = "picamframe"

worker = CameraWorker()
gallery = Gallery(worker)
timelapse = Timelapse(worker, gallery)

# 观看者计数：无人看时自动停 LV，省电减少机身发热
_viewers = 0
_viewers_lock = asyncio.Lock()
_caps_cache: dict[str, Any] | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker.start()
    yield
    try:
        timelapse.abort()
    except Exception:       # noqa: BLE001
        pass
    try:
        ops.stop_liveview(worker)
    except Exception:       # noqa: BLE001
        pass
    worker.stop()


app = FastAPI(title="PiCamControl", lifespan=lifespan)


def _err(e: BaseException) -> HTTPException:
    """把相机错误翻译成前端能读懂的话。"""
    if isinstance(e, gp.GPhoto2Error):
        msg = str(e)
        if e.code == gp.GP_ERROR_IO_USB_CLAIM:
            msg = "相机被其他进程占用（检查是否有旧服务在跑）"
        elif e.code == gp.GP_ERROR_CAMERA_BUSY:
            msg = "相机忙，请稍后重试"
        elif e.code == gp.GP_ERROR_CAMERA_ERROR:
            # 相机拒绝了这条命令。对焦驱动时最常见的原因是镜头到了行程末端
            msg = "相机拒绝该操作（手动对焦时通常是已到对焦行程末端）"
        return HTTPException(503, msg)
    if isinstance(e, TimeoutError):
        return HTTPException(504, "相机操作超时")
    # 相机不在（关机/拔线）时 worker 直接快速失败，别让请求挂满 30 秒
    if isinstance(e, ConnectionError):
        return HTTPException(503, str(e))
    if isinstance(e, (ValueError, PermissionError)):
        return HTTPException(400, str(e))
    # ops 层用 RuntimeError 表示"相机当前状态不允许这么做"，且消息已是人话
    # （如 LV 被 Bulb 档禁止、AF 合不上焦），直接透出，别裹成 500
    if isinstance(e, RuntimeError):
        return HTTPException(409, str(e))
    return HTTPException(500, str(e))


async def _run(fn, *a, **kw):
    """把阻塞的相机调用挪出事件循环。"""
    try:
        return await asyncio.to_thread(fn, *a, **kw)
    except HTTPException:
        raise
    except BaseException as e:      # noqa: BLE001
        raise _err(e) from e


# ---------- 状态 ----------

@app.get("/api/status")
async def status() -> dict[str, Any]:
    st = worker.snapshot()
    return {
        "camera": st,
        "timelapse": timelapse.snapshot(),
        "viewers": _viewers,
    }


@app.get("/api/capabilities")
async def capabilities(refresh: bool = False) -> dict[str, Any]:
    global _caps_cache
    if _caps_cache is None or refresh:
        _caps_cache = await _run(ops.read_capabilities, worker)
    return _caps_cache


@app.get("/api/params")
async def get_params() -> dict[str, Any]:
    return await _run(ops.read_params, worker)


class ParamSet(BaseModel):
    value: Any


@app.post("/api/params/{name}")
async def set_param(name: str, body: ParamSet) -> dict[str, Any]:
    return await _run(ops.set_param, worker, name, body.value)


# ---------- LiveView ----------

@app.post("/api/liveview/start")
async def lv_start() -> dict[str, Any]:
    return await _run(ops.start_liveview, worker)


@app.post("/api/liveview/stop")
async def lv_stop() -> dict[str, Any]:
    return await _run(ops.stop_liveview, worker)


async def _mjpeg():
    """MJPEG 流。按新帧推送，不重复推同一帧。"""
    global _viewers
    async with _viewers_lock:
        _viewers += 1
        first = _viewers == 1
    try:
        if first and not worker.snapshot()["lv_active"]:
            try:
                await asyncio.to_thread(ops.start_liveview, worker)
            except Exception as e:      # noqa: BLE001
                log.warning("自动启动 LV 失败: %s", e)

        seq = -1
        idle_since = time.monotonic()
        while True:
            data, seq = await asyncio.to_thread(
                worker.latest_frame, seq, 5.0)
            if data is None:
                # 5 秒没有新帧：相机可能在重连或 LV 被关
                if time.monotonic() - idle_since > 30:
                    break
                if not worker.snapshot()["connected"]:
                    await asyncio.sleep(1.0)
                continue
            idle_since = time.monotonic()
            yield (b"--" + BOUNDARY.encode() + b"\r\n"
                   b"Content-Type: image/jpeg\r\n"
                   b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n"
                   + data + b"\r\n")
    finally:
        async with _viewers_lock:
            _viewers -= 1
            last = _viewers <= 0
        # 延时任务在跑时不要动 LV
        if last and not timelapse.snapshot()["running"]:
            try:
                await asyncio.to_thread(ops.stop_liveview, worker)
            except Exception:       # noqa: BLE001
                pass


@app.get("/stream.mjpg")
async def stream() -> StreamingResponse:
    return StreamingResponse(
        _mjpeg(),
        media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
        headers={"Cache-Control": "no-store, no-cache", "Pragma": "no-cache"},
    )


# ---------- 放大与对焦 ----------

class ZoomBody(BaseModel):
    level: str


@app.post("/api/zoom")
async def zoom(body: ZoomBody) -> dict[str, Any]:
    caps = await capabilities()
    return await _run(ops.set_zoom, worker, body.level, caps.get("sensor"))


class AfAreaBody(BaseModel):
    """浏览器点击位置。

    x/y 是在预览图内的像素坐标，frame_w/h 是该预览图的显示尺寸。
    换算到传感器坐标由服务端完成——changeafarea 要的是 6000x4000 空间。
    """
    x: float
    y: float
    frame_w: float = Field(gt=0)
    frame_h: float = Field(gt=0)


@app.post("/api/focus/area")
async def focus_area(body: AfAreaBody) -> dict[str, Any]:
    """把点击的位置设为 AF 点（同时也是放大窗口的中心）。

    语义统一：无论当前放没放大，点哪儿哪儿就成为画面中心。
      未放大——整幅传感器都在画面里，点击位置按比例直接映射到传感器坐标；
      已放大——画面只是传感器上的一个窗口，点击是相对窗口中心的偏移，
              要按当前档位的窗口尺寸折算回传感器坐标再叠加到旧中心上。
    """
    caps = await capabilities()
    sensor = caps.get("sensor") or {"width": 6000, "height": 4000}
    sw, sh = sensor["width"], sensor["height"]

    st = worker.snapshot()
    level = st.get("zoom_level") or "Entire Display"
    win_w, win_h = ops.zoom_window(level, sw, sh)

    if win_w >= sw and win_h >= sh:
        sx = body.x / body.frame_w * sw
        sy = body.y / body.frame_h * sh
    else:
        cx, cy = st.get("af_center") or [sw / 2, sh / 2]
        sx = cx + (body.x - body.frame_w / 2) / body.frame_w * win_w
        sy = cy + (body.y - body.frame_h / 2) / body.frame_h * win_h

    sx, sy = ops.clamp_center(sx, sy, win_w, win_h, sw, sh)
    r = await _run(ops.set_af_area, worker, sx, sy)
    r["sensor"] = sensor
    r["zoom_level"] = level
    r["window"] = [win_w, win_h]
    return r


@app.post("/api/focus/auto")
async def focus_auto() -> dict[str, Any]:
    return await _run(ops.autofocus, worker)


class ManualFocusBody(BaseModel):
    steps: int


@app.post("/api/focus/manual")
async def focus_manual(body: ManualFocusBody) -> dict[str, Any]:
    return await _run(ops.manual_focus, worker, body.steps)


# ---------- 拍照 ----------

@app.post("/api/capture")
async def do_capture() -> dict[str, Any]:
    if timelapse.snapshot()["running"]:
        raise HTTPException(409, "延时任务进行中，无法手动拍照")
    await _run(cap.ensure_capture_target, worker)
    r = await _run(cap.capture, worker)
    thumb = r.pop("thumbnail", None)
    photo = gallery.add(r["folder"], r["name"], r["at"], thumb=thumb,
                        raw_pair=r.get("raw_pair", False))
    r["key"] = photo.key
    if thumb:
        r["thumbnail_b64"] = base64.b64encode(thumb).decode()
    return r


# ---------- 相册 ----------

@app.get("/api/photos")
async def list_photos(limit: int = 60, offset: int = 0) -> dict[str, Any]:
    """本次会话拍的照片。不扫卡——扫一次要 19~34s 且会独占相机。"""
    return gallery.list(limit=max(1, min(limit, 200)), offset=max(0, offset))


def _photo_or_404(seq: int):
    photo = gallery.get(seq)
    if photo is None:
        raise HTTPException(404, "相册里没有这张照片")
    return photo


@app.get("/api/photos/{seq}/thumb")
async def photo_thumb(seq: int) -> Response:
    photo = _photo_or_404(seq)
    data = await _run(gallery.thumbnail, photo)
    # 卡上的照片不会再变，可以放心长缓存
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/photos/{seq}/preview")
async def photo_preview(seq: int) -> Response:
    """全尺寸预览。JPEG 取原图，RAW 抽内嵌的 6000x4000 预览（0.05s）。"""
    photo = _photo_or_404(seq)
    data, source = await _run(gallery.preview, photo)
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400",
                             "X-Preview-Source": source})


@app.get("/api/photos/{seq}/original")
async def photo_original(seq: int, raw: bool = False) -> Response:
    """下载原图。NEF 约 23MB，传输本身约 1s。"""
    photo = _photo_or_404(seq)
    data, name = await _run(gallery.original, photo, prefer_raw=raw)
    media = "image/jpeg" if name.upper().endswith((".JPG", ".JPEG")) else \
        "application/octet-stream"
    return Response(data, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "public, max-age=86400",
    })


# ---------- 延时 ----------

class TimelapseBody(BaseModel):
    interval: float = Field(gt=0, description="间隔秒数")
    count: int | None = Field(default=None, gt=0)
    duration: float | None = Field(default=None, gt=0)
    delay: float = Field(default=0, ge=0, description="延后开始秒数")


@app.get("/api/timelapse")
async def timelapse_status() -> dict[str, Any]:
    return timelapse.snapshot()


@app.post("/api/timelapse/start")
async def timelapse_start(body: TimelapseBody) -> dict[str, Any]:
    if body.count is None and body.duration is None:
        raise HTTPException(400, "需指定总张数或总时长")
    cfg = TimelapseConfig(
        interval=body.interval,
        count=body.count,
        duration=body.duration,
        start_at=(time.monotonic() + body.delay) if body.delay else None,
    )
    try:
        timelapse.start(cfg)
    except (RuntimeError, ValueError) as e:
        raise HTTPException(400, str(e)) from e
    return timelapse.snapshot()


@app.post("/api/timelapse/pause")
async def timelapse_pause() -> dict[str, Any]:
    timelapse.pause()
    return timelapse.snapshot()


@app.post("/api/timelapse/resume")
async def timelapse_resume() -> dict[str, Any]:
    timelapse.resume()
    return timelapse.snapshot()


@app.post("/api/timelapse/abort")
async def timelapse_abort() -> dict[str, Any]:
    await asyncio.to_thread(timelapse.abort)
    return timelapse.snapshot()


# ---------- 静态页 ----------

@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
