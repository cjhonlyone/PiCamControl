#!/usr/bin/env python3
"""相机能力探测。

默认只读：连接相机、导出完整 config 树、检查关键功能是否存在。
--live 会实际启动 LiveView，实测帧率、放大档位与对焦驱动（会抬起反光镜）。

用法（从任意目录）:
    .venv/bin/python tools/probe.py
    .venv/bin/python tools/probe.py --live

输出默认写到仓库根：probe_report.json 与 probe_frames/（都已 gitignore）。
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import gphoto2 as gp

# 产物锚定到仓库根，不跟着 cwd 跑
REPO_ROOT = Path(__file__).resolve().parent.parent

# 关注的功能点：探测结果决定前端点亮哪些功能
FEATURES = {
    "viewfinder": "实时预览开关",
    "liveviewimagezoomratio": "硬件放大对焦",
    "changeafarea": "点击对焦",
    "autofocusdrive": "自动对焦触发",
    "manualfocusdrive": "手动微调焦",
    "capturetarget": "存储位置",
    "iso": "ISO",
    "shutterspeed": "快门",
    "f-number": "光圈",
    "exposurecompensation": "曝光补偿",
    "whitebalance": "白平衡",
    "imagequality": "画质",
    "imagesize": "尺寸",
    "focusmode": "对焦模式",
    "expprogram": "曝光模式",
    "meteringmode": "测光（D7200 无此项，真名见下）",
    "exposuremetermode": "测光模式",
    "lightmeter": "测光读数（1 格 = 1/6 EV）",
    "lowlight": "低光提示",
    "batterylevel": "电量",
}

WIDGET_TYPES = {
    gp.GP_WIDGET_WINDOW: "window",
    gp.GP_WIDGET_SECTION: "section",
    gp.GP_WIDGET_TEXT: "text",
    gp.GP_WIDGET_RANGE: "range",
    gp.GP_WIDGET_TOGGLE: "toggle",
    gp.GP_WIDGET_RADIO: "radio",
    gp.GP_WIDGET_MENU: "menu",
    gp.GP_WIDGET_DATE: "date",
}


def walk(widget, path=""):
    """递归展开 config 树。"""
    name = widget.get_name()
    wtype = widget.get_type()
    full = f"{path}/{name}" if path else f"/{name}"

    node = {
        "path": full,
        "name": name,
        "label": widget.get_label(),
        "type": WIDGET_TYPES.get(wtype, str(wtype)),
        "readonly": bool(widget.get_readonly()),
    }

    if wtype in (gp.GP_WIDGET_WINDOW, gp.GP_WIDGET_SECTION):
        node["children"] = [walk(widget.get_child(i), full)
                            for i in range(widget.count_children())]
        return node

    try:
        node["value"] = widget.get_value()
    except gp.GPhoto2Error as e:
        node["value"] = f"<读取失败: {e}>"

    if wtype in (gp.GP_WIDGET_RADIO, gp.GP_WIDGET_MENU):
        node["choices"] = [widget.get_choice(i)
                           for i in range(widget.count_choices())]
    elif wtype == gp.GP_WIDGET_RANGE:
        lo, hi, step = widget.get_range()
        node["range"] = {"min": lo, "max": hi, "step": step}

    return node


def flatten(node, out=None):
    out = {} if out is None else out
    if "children" in node:
        for c in node["children"]:
            flatten(c, out)
    else:
        out[node["name"]] = node
    return out


def probe_liveview(camera, report, outdir):
    """实测 LiveView：帧率、分辨率、放大档位、对焦驱动。"""
    lv = {}
    print("\n=== LiveView 实测 ===")

    # 启动前先问相机为什么不能开 LV，避免只拿到无信息量的 -1
    try:
        pro = camera.get_config().get_child_by_name("liveviewprohibit").get_value()
        lv["prohibit"] = pro
        print(f"  禁止条件: {pro}")
    except gp.GPhoto2Error:
        pass

    cfg = camera.get_config()
    try:
        vf = cfg.get_child_by_name("viewfinder")
        vf.set_value(1)
        camera.set_config(cfg)
        time.sleep(1.0)
        print("  viewfinder=1 已下发（反光镜应已抬起）")
    except gp.GPhoto2Error as e:
        print(f"  viewfinder 设置失败: {e}")
        print("  提示: 若 shutterspeed 为 Bulb/Time，LV 会被禁止，需先改为常规快门")

    # 抓帧测速。以唯一帧计真实帧率：满速轮询时约 3/4 是重复帧
    t0, sizes, hashes = time.monotonic(), [], []
    outdir.mkdir(exist_ok=True)
    try:
        while time.monotonic() - t0 < 5.0:
            cf = camera.capture_preview()
            # CameraFile 必须存活到拷贝完成，否则读到已释放内存（见 docs/hardware-findings.md 3.2）
            data = bytes(cf.get_data_and_size())
            del cf
            sizes.append(len(data))
            hashes.append(hashlib.md5(data).hexdigest())
            if len(sizes) == 1:
                p = outdir / "frame_x1.jpg"
                p.write_bytes(data)
                try:
                    from PIL import Image
                    with Image.open(p) as im:
                        lv["resolution"] = f"{im.width}x{im.height}"
                        print(f"  分辨率: {im.width}x{im.height}")
                except Exception:
                    pass
        dt = time.monotonic() - t0
        uniq = len(set(hashes))
        lv["calls_per_sec"] = round(len(hashes) / dt, 1)
        lv["fps"] = round(uniq / dt, 1)
        lv["dup_ratio"] = round(1 - uniq / len(hashes), 2)
        lv["avg_frame_kb"] = round(sum(sizes) / len(sizes) / 1024, 1)
        print(f"  调用速率: {lv['calls_per_sec']} calls/s")
        print(f"  真实帧率: {lv['fps']} fps（重复帧占比 {lv['dup_ratio']:.0%}）")
        print(f"  平均帧: {lv['avg_frame_kb']} KB")
    except gp.GPhoto2Error as e:
        lv["error"] = str(e)
        print(f"  抓帧失败: {e}")

    # 放大档位——最关键的一项
    cfg = camera.get_config()
    try:
        z = cfg.get_child_by_name("liveviewimagezoomratio")
        choices = [z.get_choice(i) for i in range(z.count_choices())]
        lv["zoom_choices"] = choices
        lv["zoom_current"] = z.get_value()
        print(f"  放大档位: {choices}")

        for val in [c for c in choices if "Unknown" not in c][1:]:
            try:
                c2 = camera.get_config()
                c2.get_child_by_name("liveviewimagezoomratio").set_value(val)
                camera.set_config(c2)
                time.sleep(1.2)
                for _ in range(5):          # 丢弃切档过渡帧
                    cf = camera.capture_preview()
                    del cf
                cf = camera.capture_preview()
                data = bytes(cf.get_data_and_size())
                del cf
                fn = outdir / f"frame_zoom_{val.replace('%', 'pct').replace(' ', '_')}.jpg"
                fn.write_bytes(data)
                print(f"    档位 {val}: -> {fn.name}")
            except gp.GPhoto2Error as e:
                print(f"    档位 {val} 失败: {e}")

        # 复位
        c2 = camera.get_config()
        c2.get_child_by_name("liveviewimagezoomratio").set_value(choices[0])
        camera.set_config(c2)
    except gp.GPhoto2Error as e:
        lv["zoom_error"] = str(e)
        print(f"  放大档位不可用: {e}")

    # 手动对焦驱动：验证 set_changed 是否能连续生效
    try:
        cfg = camera.get_config()
        mf = cfg.get_child_by_name("manualfocusdrive")
        mtype = WIDGET_TYPES.get(mf.get_type())
        lv["manualfocusdrive_type"] = mtype
        if mtype in ("radio", "menu"):
            lv["manualfocusdrive_choices"] = [
                mf.get_choice(i) for i in range(mf.count_choices())]
            print(f"  手动对焦取值: {lv['manualfocusdrive_choices']}")
        elif mtype == "range":
            lo, hi, st = mf.get_range()
            lv["manualfocusdrive_range"] = {"min": lo, "max": hi, "step": st}
            print(f"  手动对焦范围: {lo}..{hi} step {st}")
    except gp.GPhoto2Error as e:
        lv["manualfocusdrive_error"] = str(e)
        print(f"  手动对焦不可用: {e}")

    # 关闭 LV
    try:
        cfg = camera.get_config()
        cfg.get_child_by_name("viewfinder").set_value(0)
        camera.set_config(cfg)
        print("  viewfinder=0 已下发")
    except gp.GPhoto2Error:
        pass

    report["liveview"] = lv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true",
                    help="实测 LiveView（会抬起反光镜）")
    ap.add_argument("-o", "--out", default=str(REPO_ROOT / "probe_report.json"))
    args = ap.parse_args()

    gp.check_result(gp.use_python_logging())
    camera = gp.Camera()
    try:
        camera.init()
    except gp.GPhoto2Error as e:
        print(f"相机连接失败: {e}", file=sys.stderr)
        if e.code == -53:
            print("提示: 设备被占用。先停掉 aircraft-camera.service", file=sys.stderr)
        return 1

    report = {}
    try:
        abilities = camera.get_abilities()
        report["model"] = abilities.model
        print(f"机身: {abilities.model}")

        summary = camera.get_summary()
        report["summary"] = str(summary)

        cfg = camera.get_config()
        tree = walk(cfg)
        report["config_tree"] = tree
        flat = flatten(tree)
        report["config_flat"] = flat

        print(f"\n=== 关键功能 ({len(flat)} 个配置项) ===")
        support = {}
        for key, desc in FEATURES.items():
            node = flat.get(key)
            support[key] = node is not None
            if node:
                extra = ""
                if "choices" in node:
                    ch = node["choices"]
                    extra = f" [{len(ch)} 选项] 当前={node.get('value')}"
                elif "range" in node:
                    r = node["range"]
                    extra = f" [{r['min']}..{r['max']}] 当前={node.get('value')}"
                else:
                    extra = f" 当前={node.get('value')}"
                print(f"  ✓ {desc:<12} {key}{extra}")
            else:
                print(f"  ✗ {desc:<12} {key}  —— 不可用")
        report["support"] = support

        if args.live:
            probe_liveview(camera, report, REPO_ROOT / "probe_frames")
        else:
            print("\n（加 --live 可实测 LiveView 与放大对焦）")

    finally:
        camera.exit()

    Path(args.out).write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n完整报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
