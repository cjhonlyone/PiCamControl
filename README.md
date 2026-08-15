# PiCamControl

树莓派上的 gphoto2 相机 Web 遥控。手机/电脑连同一局域网即可打开网页，实时预览、
放大对焦、拍照、跑延时。照片只留在相机 SD 卡上，不下载到树莓派。

已在 **Nikon D7200** 上逐项实测通过。所有实测数据见 [docs/hardware-findings.md](docs/hardware-findings.md)，
需求与设计见 [docs/requirements.md](docs/requirements.md)，上游示例与 issue 出处见
[docs/references.md](docs/references.md)。

## 功能

| 功能 | 说明 |
| --- | --- |
| 实时预览 | MJPEG 流，640x424，稳定 ~30 fps（硬件上限 41.6 fps） |
| 放大对焦 | 硬件放大 25% / 50% / 100% / 200%，点画面选放大位置 |
| 对焦 | 点击自动对焦 + 手动步进微调（步长 10/25/50/200/1000 可选，长按连续步进）。**自动对焦目前在本机失败，见下文**；手动步进已验证可靠 |
| 拍照 | 单张，返回 160x120 缩略图做即时确认；原图留在卡上 |
| 远程看片 | 本次服务启动后拍的照片进相册，缩略图 + 全尺寸大图（RAW 走内嵌预览），可下原图 |
| 延时摄影 | 指定间隔 + 总张数/总时长，可延后开始、暂停、继续、中止 |
| 相机参数 | ISO、快门、光圈、曝光补偿、白平衡、画质、尺寸等在线可调 |
| 状态 | 机型、电量、帧率、连接状态；断线自动重连（退避 1→30s） |

## 快速开始

```bash
git clone <repo> PiCamControl && cd PiCamControl
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
.venv/bin/python -m uvicorn picam.app:app --host 0.0.0.0 --port 8080
```

浏览器打开 `http://<树莓派IP>:8080`。

### 开机自启

```bash
./deploy/install.sh          # 换端口：PORT=9000 ./deploy/install.sh
```

安装路径和运行用户由脚本自己推导（仓库在哪就装哪，用当前用户跑），不写死在单元文件里；
`deploy/picam.service.in` 是模板，渲染后才落到 `/etc/systemd/system/picam.service`。
脚本还会先停掉抢相机的 `aircraft-camera.service`（若存在），再设为开机自启。

```bash
sudo systemctl status picam      # 看状态
journalctl -u picam -f           # 看日志
sudo systemctl restart picam     # 重启
```

## 架构

```
浏览器 ──HTTP/MJPEG──> FastAPI (picam/app.py)
                          │  asyncio.to_thread
                          ▼
                   ops.py / capture.py        ← 操作与延时调度
                          │  worker.submit()
                          ▼
                   CameraWorker (camera.py)   ← 唯一摸相机的线程
                          │  libgphoto2
                          ▼
                       Nikon D7200
```

**最重要的一条约束**：libgphoto2 的 camera handle 不是线程安全的。所有相机操作
必须经 `worker.submit()` 串行到那一个线程上，任何地方都不得直接调 `gp.Camera`。
预览取帧用低优先级排队，交互操作插队在前。

### 目录

| 路径 | 作用 |
| --- | --- |
| `picam/camera.py` | 相机工作线程：串行化、重连、预览帧分发 |
| `picam/ops.py` | 参数读写、LiveView、放大、对焦 |
| `picam/capture.py` | 拍照与延时调度器 |
| `picam/gallery.py` | 本次会话的照片索引、缩略图缓存、RAW 内嵌预览抽取 |
| `picam/app.py` | FastAPI 路由、MJPEG 流、坐标换算 |
| `static/` | 前端单页（手机优先） |
| `deploy/` | systemd 单元模板与安装脚本 |
| `docs/` | 硬件实测结论、需求与设计、参考资料出处 |
| `tools/probe.py` | 相机能力探测，输出 `probe_report.json` |
| `tools/hardware_check.py` | 接真机的核心层自检（不经 Web） |
| `third_party/` | 上游示例与网页存档，本地参考用，**不入库**（见 `docs/references.md`） |

## 踩过的坑

这些都是实测踩出来的，改代码前建议先读一遍，`docs/hardware-findings.md` 有完整记录。

- **CameraFile 的生命周期**：`get_data_and_size()` 返回的是内部缓冲区的视图。
  写成 `bytes(cam.capture_preview().get_data_and_size())` 会读到已释放内存——拿到的
  是指针字节而不是 JPEG。必须先把 CameraFile 存进变量，拷完再释放。
- **快门是 Bulb/Time 时 LiveView 起不来**，只报 `-1 Unspecified error`。机身自己在
  只读的 `liveviewprohibit` 里写了真实原因，所以开 LV 前先读它，把原因原样报给前端。
- **`changeafarea` 用的是传感器坐标**（6000x4000），不是预览图的 640x424；格式是
  `"3000x2000"`，用逗号会报 `-2`。这个 widget 只写，回读恒为 `0x0`，无法验证——
  当初是用 200% 放大帧的亮度统计比对出来的。换算在服务端 `app.py:focus_area` 做。
- **`manualfocusdrive` 要求 `liveviewaffocus = Single-servo AF`**，否则报 `-1`
  或 `-110`。已在 `ops._ensure_mf_ready()` 里自动切换。
- **手动对焦有最小步长 10**。|steps| ≤ 6 一定被拒，7~9 只有一个方向能用，
  ≥10 双向稳定。机身对"步长太小"和"撞到行程末端"复用同一个 -113，所以
  `ops.manual_focus` 在下发前就挡掉小于 10 的值，免得给出完全不对的提示。
- **同向连续步进要 `set_changed(1)`**，否则值没变化，libgphoto2 不会重发指令，
  第二步静默失效（python-gphoto2 issue #135）。
- **`-113 Camera could not complete operation` 不是致命错误**。手动对焦撞到镜头
  行程末端就会返回它。曾把它当会话已死处理，结果每次撞极限都要重连一次、白丢 LV。
  真死了的话下一条命令会返回 IO 错误，届时再重连。
- **`liveviewimagezoomratio` 的选项里有 `Unknown value 000N` 空洞**，前端要过滤掉，
  可用档位只有 `Entire Display / 25% / 50% / 100% / 200%`。
- **D7200 没有 `meteringmode`**，参数列表里不要放。
- **失败的 `autofocusdrive` 会卡住后续的 `manualfocusdrive`**（一直回 `-110`，
  不自愈），停/开一次 LV 才能解开。`ops.manual_focus` 已内置这个自愈重试。
- **`readonly` 不是固定属性**。LV 开着时 `expprogram` 变成可写（误触就会把 M 改成 P），
  而 `shutterspeed` / `f-number` 变成只读且读数是实时测光值而非设定值；关掉 LV 全部
  自动恢复。别在 LV 期间判断参数可改性，也别把那时的快门读数当设定值。
- **`file_read` 必须传可写的 buffer 视图**。传 `bytearray` 会静默读回全零，
  要写成 `memoryview(bytearray(n))`。相册抽 RAW 内嵌预览全靠这个部分读。
- **RAW+JPEG 时 `capture()` 只回 JPG 那一条路径**，不会补发第二个 `FILE_ADDED`
  事件。用 `file_get_info` 去卡上确认 RAW 兄弟文件要 18.8s（触发整目录扫描），
  所以改成顺手读一下 `imagequality` 推断——它就在同一次 `get_config()` 里，几乎免费。

### 自动对焦当前不可用（待现场确认）

`autofocusdrive` 在本机当前配置下几乎总是返回 `-1`，四种 `liveviewaffocus` 模式
都试过，见 `docs/hardware-findings.md` 3.8。**最可能是镜头上的 AF/M 开关拨在 M**，
机身此时无法驱动对焦马达；也可能是夜景反差不足。机身对这两种情况都只回 `-1`，
软件侧无法区分，也无法远程读到镜头开关的位置。

界面上点击对焦失败时会提示检查 AF/M 开关。**手动对焦步进走的是另一条通路，
不受影响，已验证可靠**——放大对焦的主路径是它。等能碰到相机时把开关拨到 AF 再复测。

## 行为说明

- **预览按需开关**：第一个访客打开 `/stream.mjpg` 时自动开 LV，最后一个断开时自动
  关（延时运行中除外）。反光镜不会白抬着。
- **拍照会打断预览**：先停 LV、等 0.4s 反光镜落下、拍、再自动重开 LV。所以走 Web
  的单张耗时约 6s，其中拍摄本身约 2.3s（RAW+JPEG 34MB）。
- **连接后第一张慢**：约 20s，之后稳定 2.3s。延时调度器有"跳过已错过时刻"的逻辑
  来吸收它，所以最小间隔 3s 也不会越拍越晚。
- **暂停延时时，已经在拍的那一张会拍完**，计数会再 +1。PTP 拍摄发出去就没法取消，
  这是预期行为。
- **延时期间保持 LV 关闭**，减少发热和无用开销。任务结束后若原本开着会自动恢复。
- **延时状态不落盘**。定位是小时级延时，掉电不续拍。

### 相册

- **只索引本次服务启动后拍的照片**，不扫卡。列一次卡上目录要 18.8s（803 张）到
  34.3s（1427 张），一开机就扫会把界面卡死；而"看刚拍的"覆盖了绝大多数场景。
  重启服务后相册清空，卡上照片一张不少。
- **点开大图默认不下原图**。JPEG 直接取原图（3.4MB / 0.15s）；RAW 只读文件头后
  1MB 的窗口，从里面抽出机身自带的 **6000x4000 内嵌预览**（471KB / 0.05s）——
  比拉整个 23MB 的 NEF 少传 46 倍数据，看构图和合焦完全够用。要原图点"下载原图"。
- **大图上点一下切换 100% 实际像素**（`image-rendering: pixelated`），用来核对合焦。
- 缩略图在内存里缓存最近 300 张，索引最多留 2000 条。

## 长时间延时前的建议

跑几小时的任务前，把 USB 自动挂起彻底关掉，避免半夜掉线：

```bash
# 编辑 /boot/firmware/cmdline.txt，在同一行末尾追加：
usbcore.autosuspend=-1
# 然后重启
```

（当前系统是 `usbcore.autosuspend=2`；相机所在端口的 `power/control` 已是 `on`，
但加上内核参数更稳妥。此项尚未应用。）

其余：相机接外接电源、关掉机身自动关机、确认卡里空间够。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 相机状态 + 延时状态 + 观看人数 |
| GET | `/api/capabilities` | 本机身支持的功能与传感器尺寸（`?refresh=1` 强刷） |
| GET | `/api/params` | 可调参数及其选项 |
| POST | `/api/params/{name}` | `{"value": ...}`，返回回读后的实际值 |
| POST | `/api/liveview/start` \| `/stop` | 开关 LiveView |
| GET | `/stream.mjpg` | MJPEG 流 |
| POST | `/api/zoom` | `{"level": "200%"}` |
| POST | `/api/focus/area` | `{"x","y","frame_w","frame_h"}`，显示像素坐标，服务端换算 |
| POST | `/api/focus/auto` | 自动对焦 |
| POST | `/api/focus/manual` | `{"steps": ±N}` |
| POST | `/api/capture` | 拍一张，返回 `thumbnail_b64` |
| GET | `/api/timelapse` | 延时状态 |
| POST | `/api/timelapse/start` | `{"interval", "count"\|"duration", "delay"}` |
| POST | `/api/timelapse/pause` \| `/resume` \| `/abort` | 延时控制 |
| GET | `/api/photos` | 本次会话的照片列表（`?limit`、`?offset`） |
| GET | `/api/photos/{seq}/thumb` | 160x120 缩略图 |
| GET | `/api/photos/{seq}/preview` | 全尺寸大图；响应头 `X-Preview-Source` 标明来源 |
| GET | `/api/photos/{seq}/original` | 下载原图（`?raw=1` 取 RAW 兄弟文件） |

参数设置被相机吸附到别的合法值时，返回的是回读结果，前端据此纠正 UI。

## 排障

| 现象 | 原因 / 处理 |
| --- | --- |
| `相机被其他进程占用` (-53) | 有别的程序抢了相机：`sudo systemctl stop aircraft-camera`，或 `pkill gvfs-gphoto2-volume-monitor` |
| `相机拒绝开启实时预览：...Bulb warning` | 快门在 Bulb/Time，改成具体快门速度 |
| `相机拒绝该操作` | 手动对焦时是镜头到行程末端，反向步进即可 |
| 预览黑屏但状态正常 | 镜头盖、机身取景器/LV 开关、机身是否休眠 |
| 状态一直未连接 | 相机是否开机、USB 线、`lsusb` 有没有 Nikon、用户是否在 `plugdev` 组 |

## 安全范围

仅供局域网使用，**没有任何认证**。不要把 8080 端口暴露到公网。
