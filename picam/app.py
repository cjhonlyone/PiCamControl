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

# 观看者计数：无人看时自动停 LV，省电减少机身发热。
# _lv_lock 保护的不只是这个计数，还有紧随其后的开/关 LV 调用——只锁计数是不够的。
# 刷新页面时"旧流关闭"和"新流建立"是两条互不相识的路径，若停和开能交错，就会
# 出现停排在开后面执行、LV 被关掉而新流一帧都收不到的情况（表现为刷新几次后
# 预览再也不来，30 秒后弹"预览流中断"）。
_viewers = 0
_lv_lock = asyncio.Lock()

# LV 代际号：每次有人明确要求开预览就 +1。排队中的"停 LV"靠它判断自己是否已经
# 过期——刷新页面时旧流的收尾和新页面的开启是两条独立路径，没有它就会出现停
# 排在开后面执行、刚开的预览被立刻关掉的情况。
_lv_epoch = 0

# 后台收尾任务。不留强引用会被 GC 提前回收
_bg_tasks: set[asyncio.Task] = set()

# 每条流最近一次把帧真正写出去的时刻。半开的 TCP 连接（手机息屏、掉 Wi-Fi）
# 不会报错，服务端会一直卡在写 socket 上，观看者计数永远减不到 0，相机白开着
# LV。所以除了"有没有人连着"，还要看"还在不在推进"。
_stream_progress: dict[int, float] = {}
_stream_id = 0

# 所有连接都这么久没推进一帧，就认为没人在看了
STALL_S = 25.0

# 开着 LV 却一条流都没连上来，撑这么久就关掉
NO_VIEWER_S = 20.0

_caps_cache: dict[str, Any] | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # picam 自己的日志默认不会跟着 uvicorn 的 --log-level 走：uvicorn 只配置它
    # 自己的 logger，root handler 没建起来，于是 log.info() 全部丢掉。排查卡死
    # 时"排空了几个事件""撞上 -110 重试"这些关键线索一条都看不到，只剩 ERROR。
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(levelname)s [%(name)s] %(message)s")
    worker.start()
    watchdog = asyncio.create_task(_stall_watchdog())
    yield
    watchdog.cancel()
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
    global _lv_epoch
    async with _lv_lock:
        _lv_epoch += 1
        return await _run(ops.start_liveview, worker)


@app.post("/api/liveview/stop")
async def lv_stop() -> dict[str, Any]:
    """关闭预览。

    别人还在看时只关自己这一路，不去动相机——否则一个人点"关闭预览"会把所有
    人的画面一起掐掉（实测日志里出现过）。前端点关闭时会先断开 <img> 的连接，
    真正的停止由最后一个观看者断开时的收尾完成。
    """
    async with _lv_lock:
        if _viewers > 0:
            return {"lv_active": worker.snapshot()["lv_active"],
                    "viewers": _viewers}
        return await _run(ops.stop_liveview, worker)


async def _ensure_lv_on() -> None:
    """有人在看就保证 LV 是开着的。条件必须在锁内重新判断，不能沿用锁外的快照。"""
    global _lv_epoch
    async with _lv_lock:
        _lv_epoch += 1
        if _viewers > 0 and not worker.snapshot()["lv_active"]:
            try:
                await asyncio.to_thread(ops.start_liveview, worker)
            except Exception as e:      # noqa: BLE001
                log.warning("自动启动 LV 失败: %s", e)


async def _maybe_stop_lv(epoch: int) -> None:
    """最后一个观看者走了就停 LV。

    epoch 是排队时的代际号：排队期间只要有人明确要求开预览（刷新页面就是这个
    场景），代际号就变了，这次停止作废。否则会出现"停"排在"开"后面执行、
    刚开的预览被立刻关掉、新流一帧都收不到的情况。
    """
    async with _lv_lock:
        if epoch != _lv_epoch or _viewers > 0:
            return
        if timelapse.snapshot()["running"]:     # 延时任务在跑时不要动 LV
            return
        if not worker.snapshot()["lv_active"]:
            return
        try:
            await asyncio.to_thread(ops.stop_liveview, worker)
        except Exception:       # noqa: BLE001
            pass


async def _mjpeg():
    """MJPEG 流。按新帧推送，不重复推同一帧。"""
    global _viewers, _stream_id
    # 事件循环是单线程的，这几行之间没有 await，计数不需要加锁
    _viewers += 1
    _stream_id += 1
    sid = _stream_id
    _stream_progress[sid] = time.monotonic()
    try:
        await _ensure_lv_on()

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
            # 能回到这里说明上一帧已经交给传输层了，客户端还在收
            _stream_progress[sid] = time.monotonic()
    finally:
        _viewers -= 1
        _stream_progress.pop(sid, None)
        # 收尾多半跑在"客户端已断开、任务已被取消"的上下文里，此时任何 await
        # 都会立刻再抛一次 CancelledError——原来把停 LV 直接写在这儿，结果是
        # 最后一个观看者走了 LV 也停不掉。所以这里只做同步的事，停 LV 丢给一个
        # 独立任务。
        if _viewers <= 0:
            try:
                task = asyncio.get_running_loop().create_task(
                    _maybe_stop_lv(_lv_epoch))
                _bg_tasks.add(task)             # 不留引用会被 GC 掉
                task.add_done_callback(_bg_tasks.discard)
            except RuntimeError:                # 事件循环已经关了
                pass


async def _stall_watchdog() -> None:
    """没人真在看时把 LV 关掉的兜底。管两种收尾都够不着的情况：

    1. 半开连接：客户端不响地断了（手机息屏、掉 Wi-Fi），生成器阻塞在写 socket
       上，TCP 要十几分钟才放弃，收尾根本不跑，观看者计数一直下不来。
    2. 只调了 /api/liveview/start 却没人连上来（开了预览就把页面关了）。

    两种都表现为相机白开着 LV 发热耗电。连接本身留给 TCP 自己去超时。
    """
    idle_since: float | None = None
    while True:
        await asyncio.sleep(5.0)
        try:
            now = time.monotonic()
            if (not worker.snapshot()["lv_active"]
                    or timelapse.snapshot()["running"]):
                idle_since = None
                continue

            async with _lv_lock:
                if not _stream_progress:
                    idle_since = idle_since or now
                    if now - idle_since <= NO_VIEWER_S:
                        continue
                    log.info("开着 LV 但 %.0f 秒无人连接，停 LV", NO_VIEWER_S)
                elif any(now - t < STALL_S for t in _stream_progress.values()):
                    idle_since = None
                    continue
                else:
                    idle_since = None
                    log.warning("%d 条预览连接均已停止推进 %.0f 秒，停 LV",
                                len(_stream_progress), STALL_S)
                try:
                    await asyncio.to_thread(ops.stop_liveview, worker)
                except Exception:       # noqa: BLE001
                    pass
                idle_since = None
        except asyncio.CancelledError:
            raise
        except Exception:               # noqa: BLE001
            log.exception("预览看门狗异常")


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

class NoCacheStatic(StaticFiles):
    """静态资源一律带 no-cache。

    StaticFiles 默认只发 ETag / Last-Modified，不发 Cache-Control，浏览器于是
    按"启发式新鲜度"（约为文件修改至今时长的 10%）自行缓存一段时间，期间连
    条件请求都不发。实测踩到过：改完 app.js 重启服务、开一个全新的浏览器
    profile 重新加载，跑的仍然是上一版脚本（传输 22061 字节，磁盘上是 23740）。
    改前端时这会让人以为"改了没生效"，在手机上尤其难查。

    no-cache 不是不缓存，是每次都带 ETag 回来问一句；没变就是个 304，几乎不花
    流量。照片走的是各自接口里显式设的长缓存，不受这里影响。
    """

    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html",
                        headers={"Cache-Control": "no-cache"})


app.mount("/static", NoCacheStatic(directory=STATIC_DIR), name="static")
