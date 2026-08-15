#!/usr/bin/env python3
"""CameraWorker 真机自检（不涉及 Web 层）。

验证：连接、能力探测、LV 启停、取帧、放大档位、AF 区域、手动对焦步进。

会真的驱动相机（抬反光镜、动对焦马达），所以刻意不叫 test_*.py——
避免 pytest 自动收集后在 CI 里去碰硬件。

用法（从任意目录）:
    .venv/bin/python tools/hardware_check.py
"""
import logging
import sys
import time
from pathlib import Path

# 从任意 cwd 都能跑：把仓库根加进 import 路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from picam import ops
from picam.camera import CameraWorker

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


def main() -> int:
    w = CameraWorker()
    w.start()

    # 等连接
    for _ in range(30):
        if w.snapshot()["connected"]:
            break
        time.sleep(0.5)
    st = w.snapshot()
    if not st["connected"]:
        print(f"连接失败: {st['error']}")
        return 1
    print(f"已连接: {st['model']}")

    try:
        caps = ops.read_capabilities(w)
        print(f"\n传感器尺寸: {caps['sensor']}")
        for name, d in caps["features"].items():
            if d is None:
                print(f"  ✗ {name}")
            elif "choices" in d:
                print(f"  ✓ {name} = {d['value']!r} {d['choices']}")
            elif "range" in d:
                print(f"  ✓ {name} = {d['value']!r} range={d['range']}")
            else:
                print(f"  ✓ {name} = {d['value']!r}")

        reason = ops.liveview_prohibit_reason(w)
        print(f"\nLV 禁止原因: {reason or '(无，可启动)'}")

        print("\n--- 启动 LV ---")
        ops.start_liveview(w)

        # 等首帧
        data, seq = w.latest_frame(after_seq=-1, timeout=10.0)
        if data is None:
            print("首帧超时")
            return 1
        print(f"首帧 {len(data)} 字节, JPEG={data[:2].hex()}, seq={seq}")

        # 测帧率（走 worker 的轮询循环）
        time.sleep(3.0)
        print(f"worker 报告帧率: {w.snapshot()['fps']} fps")

        # 放大档位
        print("\n--- 放大档位 ---")
        zoom_w = caps["features"].get("liveviewimagezoomratio")
        levels = [c for c in (zoom_w or {}).get("choices", [])
                  if "Unknown" not in c]
        print(f"可用: {levels}")

        # AF 点设到画面中心（传感器坐标）
        sensor = caps["sensor"]
        if sensor:
            cx, cy = sensor["width"] // 2, sensor["height"] // 2
            ops.set_af_area(w, cx, cy)
            print(f"AF 点 -> {cx}x{cy}（传感器坐标）")

        for lvl in levels:
            ops.set_zoom(w, lvl)
            time.sleep(1.2)
            d, s = w.latest_frame(after_seq=seq, timeout=5.0)
            seq = s
            print(f"  {lvl:16} 帧 {len(d) if d else 0} 字节")
        ops.set_zoom(w, levels[0])

        # 手动对焦步进：连续同向，验证 set_changed 是否让每次都生效
        print("\n--- 手动对焦步进 ---")
        mf = caps["features"].get("manualfocusdrive")
        if mf:
            for i, step in enumerate([100, 100, 100, -100, -100, -100]):
                try:
                    r = ops.manual_focus(w, step)
                    print(f"  第{i+1}次 step={step} -> {r}")
                except Exception as e:
                    print(f"  第{i+1}次 step={step} 失败: {e}")
                time.sleep(0.5)
        else:
            print("  manualfocusdrive 不可用")

        print("\n--- 关闭 LV ---")
        ops.stop_liveview(w)
        print("完成")
        return 0

    finally:
        try:
            ops.stop_liveview(w)
        except Exception:
            pass
        w.stop()


if __name__ == "__main__":
    sys.exit(main())
