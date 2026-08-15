"""相机操作。

每个函数都是投递给 CameraWorker 的一个动作，本身不碰线程。
硬件行为依据 docs/hardware-findings.md，实测过的坑都在注释里标了。
"""
from __future__ import annotations

import logging
import time
from typing import Any

import gphoto2 as gp

from .camera import PRIO_CONTROL, PRIO_PREVIEW, CameraWorker

log = logging.getLogger(__name__)

# 前端可调的参数白名单。meteringmode 在 D7200 上不存在，故不在此列；
# 实际可用项仍以运行时探测为准。
PARAM_NAMES = [
    "iso", "shutterspeed", "f-number", "exposurecompensation",
    "whitebalance", "imagequality", "imagesize", "focusmode",
    "expprogram", "capturetarget", "liveviewsize", "liveviewafmode",
]

WIDGET_TYPES = {
    gp.GP_WIDGET_TEXT: "text",
    gp.GP_WIDGET_RANGE: "range",
    gp.GP_WIDGET_TOGGLE: "toggle",
    gp.GP_WIDGET_RADIO: "radio",
    gp.GP_WIDGET_MENU: "menu",
    gp.GP_WIDGET_DATE: "date",
}


def _describe(w) -> dict[str, Any]:
    wtype = w.get_type()
    d: dict[str, Any] = {
        "name": w.get_name(),
        "label": w.get_label(),
        "type": WIDGET_TYPES.get(wtype, str(wtype)),
        "readonly": bool(w.get_readonly()),
        "value": w.get_value(),
    }
    if wtype in (gp.GP_WIDGET_RADIO, gp.GP_WIDGET_MENU):
        d["choices"] = [w.get_choice(i) for i in range(w.count_choices())]
    elif wtype == gp.GP_WIDGET_RANGE:
        lo, hi, step = w.get_range()
        d["range"] = {"min": lo, "max": hi, "step": step}
    return d


# ---------- 能力与参数 ----------

def read_capabilities(worker: CameraWorker) -> dict[str, Any]:
    """探测本机身实际支持哪些功能，前端据此点亮/隐藏 UI。"""
    def job(cam: gp.Camera) -> dict[str, Any]:
        cfg = cam.get_config()
        out: dict[str, Any] = {"features": {}, "sensor": None}

        for name in ("viewfinder", "liveviewimagezoomratio", "changeafarea",
                     "autofocusdrive", "manualfocusdrive", "batterylevel"):
            try:
                w = cfg.get_child_by_name(name)
                out["features"][name] = _describe(w)
            except gp.GPhoto2Error:
                out["features"][name] = None

        # changeafarea 用传感器坐标，需要知道全幅尺寸做换算
        try:
            size = cfg.get_child_by_name("imagesize").get_value()
            w_px, h_px = (int(x) for x in size.split("x"))
            out["sensor"] = {"width": w_px, "height": h_px}
        except (gp.GPhoto2Error, ValueError):
            pass

        try:
            out["model"] = cam.get_abilities().model
        except gp.GPhoto2Error:
            pass
        return out

    return worker.submit(job)


def read_params(worker: CameraWorker) -> dict[str, Any]:
    def job(cam: gp.Camera) -> dict[str, Any]:
        cfg = cam.get_config()
        out = {}
        for name in PARAM_NAMES:
            try:
                out[name] = _describe(cfg.get_child_by_name(name))
            except gp.GPhoto2Error:
                continue
        return out

    return worker.submit(job)


def set_param(worker: CameraWorker, name: str, value: Any) -> dict[str, Any]:
    if name not in PARAM_NAMES:
        raise ValueError(f"不允许修改 {name}")

    def job(cam: gp.Camera) -> dict[str, Any]:
        cfg = cam.get_config()
        w = cfg.get_child_by_name(name)
        if w.get_readonly():
            raise PermissionError(f"{name} 只读（由机身拨盘/镜头开关决定）")
        wtype = w.get_type()
        if wtype == gp.GP_WIDGET_RANGE:
            w.set_value(float(value))
        elif wtype == gp.GP_WIDGET_TOGGLE:
            w.set_value(int(value))
        else:
            w.set_value(value)
        cam.set_config(cfg)
        # 回读实际值：相机可能拒绝或吸附到最近的合法值
        return _describe(cam.get_config().get_child_by_name(name))

    return worker.submit(job)


def read_battery(worker: CameraWorker) -> str | None:
    def job(cam: gp.Camera) -> str | None:
        try:
            return cam.get_config().get_child_by_name("batterylevel").get_value()
        except gp.GPhoto2Error:
            return None

    return worker.submit(job)


# ---------- LiveView ----------

def liveview_prohibit_reason(worker: CameraWorker) -> str | None:
    """相机自己给出的 LV 禁止原因。

    实测：shutterspeed 为 Bulb/Time 时 LV 无法启动，且 set_config 只报无信息
    量的 -1。这里把相机的原文取出来，让前端能显示"因为 B 门"而不是"错误 -1"。
    """
    def job(cam: gp.Camera) -> str | None:
        try:
            v = cam.get_config().get_child_by_name("liveviewprohibit").get_value()
        except gp.GPhoto2Error:
            return None
        if not v or "should not be prohibited" in v:
            return None
        return v

    return worker.submit(job)


def start_liveview(worker: CameraWorker) -> dict[str, Any]:
    reason = liveview_prohibit_reason(worker)
    if reason:
        raise RuntimeError(f"相机拒绝开启实时预览：{reason}")

    def job(cam: gp.Camera) -> None:
        CameraWorker._set_cfg(cam, "viewfinder", 1)

    worker.submit(job)
    worker._lv_active = True
    # 分辨率随 liveviewsize 变，清空让首帧重新探测
    worker._set_state(lv_active=True, error=None, lv_resolution=None)
    time.sleep(1.0)             # 反光镜抬起需要时间，首帧之前会失败
    return {"lv_active": True}


def stop_liveview(worker: CameraWorker) -> dict[str, Any]:
    worker._lv_active = False

    def job(cam: gp.Camera) -> None:
        CameraWorker._set_cfg(cam, "viewfinder", 0)

    try:
        worker.submit(job)
    except gp.GPhoto2Error as e:
        log.warning("关闭 LV 失败: %s", e)
    worker._set_state(lv_active=False, fps=0.0)
    return {"lv_active": False}


def set_zoom(worker: CameraWorker, level: str) -> dict[str, Any]:
    """设置硬件放大档位。

    实测 D7200 支持 Entire Display / 25% / 50% / 100% / 200%，
    放大区域跟随 changeafarea 设定的 AF 点。
    """
    def job(cam: gp.Camera) -> dict[str, Any]:
        cfg = cam.get_config()
        w = cfg.get_child_by_name("liveviewimagezoomratio")
        choices = [w.get_choice(i) for i in range(w.count_choices())]
        if level not in choices:
            raise ValueError(f"不支持的放大档位 {level!r}，可用: {choices}")
        w.set_value(level)
        cam.set_config(cfg)
        return {"zoom": level}

    return worker.submit(job)


# ---------- 对焦 ----------

def set_af_area(worker: CameraWorker, x: int, y: int) -> dict[str, Any]:
    """设置 AF 点（同时决定放大窗口位置）。

    坐标必须是**传感器坐标系**（D7200 为 6000x4000），不是 LV 图像的
    640x424。此换算由调用方完成，本函数只做范围校验。
    实测格式为 "XxY"，逗号分隔会报 -2 Bad parameters。
    changeafarea 是只写 action，回读恒为 '0x0'，无法验证。
    """
    def job(cam: gp.Camera) -> dict[str, Any]:
        CameraWorker._set_cfg(cam, "changeafarea", f"{int(x)}x{int(y)}")
        return {"af_area": [int(x), int(y)]}

    return worker.submit(job)


class AutofocusFailed(RuntimeError):
    """机身收到了 AF 指令但没能合焦。"""


def autofocus(worker: CameraWorker) -> dict[str, Any]:
    """驱动机身自动对焦。

    实测：合不上焦时 autofocusdrive 返回 [-1] Unspecified error，与"指令不支持"
    用的是同一个码，无法区分。最常见的原因是镜头 AF/M 开关在 M（此时机身完全
    无法驱动对焦），其次是场景反差不足（夜景、纯色墙面）。
    所以这里把 -1 翻译成可操作的提示，而不是原样抛出。
    """
    def job(cam: gp.Camera) -> dict[str, Any]:
        try:
            CameraWorker._set_cfg(cam, "autofocusdrive", 1, force=True)
        except gp.GPhoto2Error as e:
            if e.code == gp.GP_ERROR:
                raise AutofocusFailed(
                    "自动对焦失败：机身没能合焦。请检查镜头 AF/M 开关是否在 AF，"
                    "以及画面是否有足够反差（夜景/纯色面对焦会失败）。"
                    "手动对焦步进不受影响，可直接使用。"
                ) from e
            raise
        return {"autofocus": "ok"}

    return worker.submit(job, timeout=30.0)


# 实测：manualfocusdrive 仅在此模式下可用
MF_REQUIRED_AFFOCUS = "Single-servo AF"

# 机身能接受的最小对焦步长（实测，见 docs/hardware-findings.md 3.12）
MIN_FOCUS_STEP = 10


def _ensure_mf_ready(cam: gp.Camera) -> None:
    """把 LV 对焦模式切到 MFDrive 唯一可用的档位。

    实测 D7200（liveviewaffocus 各档 vs manualfocusdrive）：
      Single-servo AF          -> 可用
      Full-time-servo AF       -> -110 I/O in progress（机身在连续对焦，恒忙）
      Manual Focus (selection) -> -1
      Manual Focus (fixed)     -> -1
    """
    cfg = cam.get_config()
    try:
        w = cfg.get_child_by_name("liveviewaffocus")
    except gp.GPhoto2Error:
        return                      # 机身没这项，直接试 MFDrive
    if w.get_value() == MF_REQUIRED_AFFOCUS:
        return
    choices = [w.get_choice(i) for i in range(w.count_choices())]
    if MF_REQUIRED_AFFOCUS not in choices:
        return
    w.set_value(MF_REQUIRED_AFFOCUS)
    cam.set_config(cfg)
    time.sleep(0.6)                 # 切档后机身需要片刻才接受 MFDrive


def manual_focus(worker: CameraWorker, steps: int) -> dict[str, Any]:
    """手动微调焦。steps 负值近、正值远。

    实测 D7200 的 manualfocusdrive 是 range(-32767..32767)，不是
    Near/Far 单选，且**必须先把 liveviewaffocus 切到 Single-servo AF**，
    否则报 -1 / -110（见 _ensure_mf_ready）。

    issue #135：连续下发相同值只有第一次生效，需 set_changed() 强制重发。
    真机验证：加上 set_changed 后连续两次下发相同的 100 均成功。

    步长下限是机身定的：实测 |steps| <= 6 一定报 -113，7~9 只有一个方向能用，
    >= 10 双向稳定（见 docs/hardware-findings.md 3.12）。小于 10 的直接挡掉，
    否则用户会看到"已到行程末端"这种完全不对的提示。
    """
    if steps == 0:
        raise ValueError("步长不能为 0")
    if abs(steps) < MIN_FOCUS_STEP:
        raise ValueError(
            f"步长 {steps} 太小，机身会拒绝。实测最小可用步长是 {MIN_FOCUS_STEP}。")
    def job(cam: gp.Camera) -> dict[str, Any]:
        _ensure_mf_ready(cam)
        cfg = cam.get_config()
        w = cfg.get_child_by_name("manualfocusdrive")
        lo, hi, _ = w.get_range()
        val = max(lo, min(hi, float(steps)))
        w.set_value(val)
        w.set_changed(1)        # 关键：否则连续同向步进会静默失效
        cam.set_config(cfg)
        return {"steps": val}

    try:
        return worker.submit(job, timeout=30.0)
    except gp.GPhoto2Error as e:
        if e.code != gp.GP_ERROR_CAMERA_BUSY or not worker.snapshot()["lv_active"]:
            raise
        # 实测：一次失败的 autofocusdrive 会在机身里留下没结束的对焦操作，
        # 此后 MFDrive 一直回 -110 且不会自行恢复。重开一次 LV 就能解开。
        # 只在真的撞上时才做这个补救，因为它要花掉约 2.5s。
        log.info("MFDrive 报忙（可能是上一次 AF 失败留下的），重开 LV 后重试")
        stop_liveview(worker)
        time.sleep(1.2)
        start_liveview(worker)
        return worker.submit(job, timeout=30.0)
