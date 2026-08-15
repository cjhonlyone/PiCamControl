# 参考资料

开发期查过的上游资料。原先是把 python-gphoto2 的示例代码直接拷进仓库（`ex/`），
但那些文件是 Jim Easterbrook 的 **LGPL-3.0** 代码，混在本仓库里是许可证隐患，
所以改成只留链接。本地存档在 `third_party/`（已 gitignore，不入库）。

## 上游项目

| 项目 | 链接 |
| --- | --- |
| python-gphoto2 | https://github.com/jim-easterbrook/python-gphoto2 |
| 官方示例目录 | https://github.com/jim-easterbrook/python-gphoto2/tree/main/examples |
| libgphoto2 | https://github.com/gphoto/libgphoto2 |
| 相机支持矩阵 | http://gphoto.org/proj/libgphoto2/support.php |

## 用到的官方示例

| 示例 | 从中借鉴的东西 | 落在本仓库哪 |
| --- | --- | --- |
| `preview-image.py` | `capture_preview()` 的用法；CameraFile 必须先存变量再拷贝 | `camera.py` 取帧循环 |
| `capture-image.py` | `capture()` + 等 `FILE_ADDED` 事件拿文件名 | `capture.py` |
| `wait-for-event.py` / `log_events.py` | `wait_for_event` 的超时语义、事件类型枚举 | `capture.py` 事件等待 |
| `get-capture-target.py` / `set-capture-target.py` | `capturetarget` 要用选项字符串而非序号 | `capture.ensure_capture_target()` |
| `focus-gui.py` | `manualfocusdrive` 的驱动方式、开 LV 才能对焦 | `ops.manual_focus()` |
| `camera-config-gui.py` / `cam-conf-view-gui.py` | 递归遍历 config 树、widget 类型到取值方式的映射 | `tools/probe.py` 的 `walk()` |
| `time_lapse.py` | 延时循环的基本骨架（本仓库另做了"跳过已错过时刻"的调度） | `capture.Timelapse` |

## 用到的 issue

| Issue | 标题 | 解决了什么 |
| --- | --- | --- |
| [#13](https://github.com/jim-easterbrook/python-gphoto2/issues/13) | Canon focus control? | 对焦相关 config 项的整体轮廓 |
| [#21](https://github.com/jim-easterbrook/python-gphoto2/issues/21) | Trouble with Nikon D700 | Nikon 机身的 LV/对焦怪癖，与 D7200 表现接近 |
| [#65](https://github.com/jim-easterbrook/python-gphoto2/issues/65) | 连续 `capture()` 报 "I/O in progress" 或返回同一个文件 | 拍照之间必须把事件队列排空，否则拿到上一张的文件名 |
| [#75](https://github.com/jim-easterbrook/python-gphoto2/issues/75) | 等参数更新 / `wait_for_event` 会导致拍照 | `wait_for_event` 不是纯读操作，超时值要给足但不能滥用 |
| [#112](https://github.com/jim-easterbrook/python-gphoto2/issues/112) | Apache2 connection to gphoto2 | 相机会话不能跨进程/线程共享——本仓库单 worker 线程架构的依据之一 |
| [#135](https://github.com/jim-easterbrook/python-gphoto2/issues/135) | Changing focus on Canon R | **`set_changed(1)`**：值没变时 libgphoto2 不会重发指令，同向连续步进会静默失效。见 [hardware-findings.md](hardware-findings.md) 3.5 |
| [#184](https://github.com/jim-easterbrook/python-gphoto2/issues/184) | `gp_camera_list_config` 取到的值全是 None | 只能用 `get_config()` 拿到的树去读值，不要用 list_config 那条路 |

## 机身资料

- Nikon D7200 使用说明书（快门/曝光模式与 LV 的相互限制，Bulb/Time 下禁止 LV 的原因）
- 本仓库的实测结论一律以 [hardware-findings.md](hardware-findings.md) 为准；上游资料只作为线索，
  凡与实测冲突的都以实测为准（例如 `manualfocusdrive` 在 D7200 上是 range 而非 Near/Far 单选）。
