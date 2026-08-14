# PiCamControl — 需求梳理

树莓派 4B 上的 Nikon 单反 Web 遥控系统。手机/电脑浏览器控制拍照、延时、参数、实时预览与放大对焦。

---

## 1. 已确认的环境事实

| 项 | 状态 |
|---|---|
| 硬件 | Raspberry Pi 4B 8GB，磁盘剩 18G，内存充裕 |
| gphoto2 CLI | 2.5.28 |
| **libgphoto2** | **2.5.31**（驱动 `ptp2.so` 已就位） |
| Python | 3.13.5，PEP668 受管 → **必须用 venv** |
| python-gphoto2 | 未装；**PyPI 有 cp313 aarch64 预编译 wheel（2.6.4），无需源码编译** |
| Web 依赖 | Pillow 11.1 / numpy 2.2 已装；fastapi、uvicorn 走 venv 装 |
| ffmpeg | 7.1.4 已装（延时合成视频备用） |
| 相机 | **当前未连接**，`--auto-detect` 为空 |
| udev | `60-libgphoto2-6t64.rules` 已配，PTP 设备归 `plugdev` 0664 |
| 用户权限 | ubuntu 在 `plugdev` + `sudo` 组 → **免 sudo 访问相机** |
| gvfs 冲突 | **无** `gvfs-gphoto2` 包（gvfsd 在跑但缺 gphoto2 后端，不抢相机）✅ |
| 时间同步 | NTP 已同步，Asia/Singapore ✅（延时摄影依赖） |
| sudo | **需要密码**（装 systemd 服务时需你手动执行） |

### 两个必须处理的环境隐患

1. **USB 自动挂起**：`usbcore.autosuspend=2`（2 秒）。长时间延时会导致相机掉线 → 需设为 `-1` 或对相机设 `power/control=on`。
2. **现有服务抢相机**：`aircraft-camera.service`（飞机追踪，Flask + **8000 端口**，已跑 5 天，开机自启）持有 `gp.Camera()` 常驻会话。
   - **已决定：停用并 disable 该服务，PiCamControl 独占相机。**
   - PiCamControl 使用 **8080 端口**。

---

## 2. 关键技术结论（已通过驱动二进制 + 资料交叉验证）

我直接从 `ptp2.so` 中提取了 config 名，确认以下能力真实存在：

| 能力 | gphoto2 config | 驱动内验证 |
|---|---|---|
| 实时预览 | `viewfinder` + `capture_preview()` | ✅ `StartLiveView` / `EndLiveView` / `GetLiveViewImg` |
| **硬件放大对焦** | `liveviewimagezoomratio` | ✅ 字符串存在（PTP 属性 0xD1A2） |
| 手动微调焦 | `manualfocusdrive` | ✅ `_put_Nikon_MFDrive`，取值 `Near 1..3 / Far 1..3` |
| 自动对焦 | `autofocusdrive` | ✅ `_put_Nikon_AFDrive` |
| 点击对焦 | `changeafarea`（`"x,y"`） | ✅ `_put_Nikon_ChangeAfArea`，驱动内含提示"**只在 LiveView 模式下工作**" |
| 存储目标 | `capturetarget` = `Memory card` | ✅ 支持 `Memory card` / `Internal RAM` |
| 参数 | `iso` `shutterspeed` `f-number` `exposurecompensation` `imagequality` `imagesize` `whitebalance` `focusmode` `expprogram` `meteringmode` `batterylevel` | ✅ 均存在 |

**放大对焦是真硬件放大**：设 `liveviewimagezoomratio` > 0 时，相机返回的是传感器子区域的**真实像素**（仍是 640x480 / 1024x680 的 JPEG），不是把小图放大——这正是精确合焦所需。放大区域的位置由 `changeafarea` 设定的 AF 点决定（Nikon 无独立的 zoom position 属性）。

### 预期性能
- LV 分辨率：老机身 640x480；D750/D7200/D800/D850/D500 等为 1024x680
- 帧率：相机端 8–15 fps，Pi 端到端 **5–12 fps**（瓶颈是 PTP 往返延迟与 Pi CPU，不是 USB 带宽）

---

## 3. 最大的未知数：你的具体机身型号

你选了「Nikon D 系列单反」但未定型号。**这直接决定放大对焦能否实现**：

| 机身 | LiveView | 放大对焦 / 点击对焦 |
|---|---|---|
| D7000/D7100/D7200/D7500 | ✅ | ✅ 可用 |
| D600/D610/D750/D780 | ✅ | ✅ 可用 |
| D800/D810/D850 | ✅ 1024x680 | ✅ 最完整 |
| D500/D4/D4s/D5/D6 | ✅ | ✅ 最完整 |
| D90 | ✅ 640x480 | ⚠️ 配置项少 |
| D5000–D5600 | ⚠️ 基本可用 | ⚠️ 不确定，D5600 受限 |
| D3100–D3500 | ⚠️ 不稳定 | ❌ 常缺失（D3400/D3500 的 PTP 尤其残缺） |
| D3000 / D40–D200 | ❌ 无 LV | ❌ |

**应对策略（无论什么机身都成立）：第一步写一个能力探测脚本**，插上相机跑一遍，枚举真实 config 树，据此点亮/灰掉前端功能。**不硬编码任何假设。** 放大对焦若探测不到，降级为客户端裁剪预览图（非真 100%，但仍有参考价值）。

---

## 4. 功能需求

### 4.1 实时预览
- 相机 LV JPEG 帧 → MJPEG 流（`multipart/x-mixed-replace`）推给浏览器，无需额外编解码
- 前端显示帧率、连接状态
- 无人观看时自动停 LV（省电、减少机身发热）

### 4.2 放大对焦（核心诉求，两种方式都要）
- **点击对焦**：点预览画面任意位置 → `changeafarea` 设 AF 点 → `autofocusdrive` 触发合焦
- **放大微调**：`liveviewimagezoomratio` 切 x1/x2/x4/x8，配合 `manualfocusdrive` 的 Near/Far 六档步进精调
- 前端提供 ±1/±2/±3 六个步进按钮；**必须节流**（每次 MFDrive 后要等 device-ready，否则报 PTP Device Busy）
- 可选：显示对比度峰值数值辅助合焦判断

### 4.3 拍照
- 单张即拍
- **照片只存相机 SD 卡**（`capturetarget=Memory card`）——你的选择
- 拍完从相机取**缩略图**回传网页做即时确认（不下载原图，保证速度）

### 4.4 定时 / 延时拍摄（小时级）
- 参数：间隔、总张数或总时长、可选起拍时间
- 运行中显示：已拍张数、剩余、下一张倒计时、预计结束时间
- 可暂停 / 继续 / 中止
- **拍摄序列策略（可靠性优先）**：停 LV → 等 device-ready → 触发快门 → 等 `GP_EVENT_FILE_ADDED` → 重启 LV。比带着 LV 直接拍稳得多。
- 小时级场景**不做**断电续拍持久化（按你的选择，任务存内存即可）
- 但**必须做**相机瞬断自动重连重试，否则跑几小时中途掉一次就全废

### 4.5 相机参数控制
- 读取当前值 + 可选值列表，动态渲染（不写死选项）
- 至少覆盖：ISO、快门、光圈、曝光补偿、白平衡、测光、画质/尺寸、对焦模式
- 显示电量 `batterylevel`（长时间延时的关键指标）

### 4.6 状态与容错
- 相机连接状态、型号、电量、剩余卡容量
- 断线自动重连（指数退避）
- 错误在网页上明确显示，而不是静默失败

---

## 5. 架构要点

**技术栈**：Python 3.13 venv + FastAPI + uvicorn，前端原生 HTML/JS（无构建步骤，Pi 上省事）。

### 最重要的架构约束
> **libgphoto2 的 camera handle 不是线程安全的。**

所有相机操作必须**串行化到单一专属线程**，通过命令队列进出。这是整个项目的头号设计要求——LV 取帧、拍照、改参数、对焦如果并发调用同一 handle，必然随机崩溃。

```
浏览器 ──HTTP/MJPEG──> FastAPI ──队列──> 相机工作线程（独占 gp.Camera）──USB──> Nikon
                                          ↑ 唯一接触 libgphoto2 的地方
```

- **长驻会话**：保持单个 `gp.Camera()` 常驻（init 要 0.5–2s，按次重连既慢又更易失败）
- 延时任务作为调度器投递到同一队列，与手动操作共用一条串行通道，天然互斥
- 检测 `-53` / `-7` / IO 错误 → `exit()` → 退避 → `init()` 重连

### 部署
- systemd 服务，开机自启，`SupplementaryGroups=plugdev`，`Restart=on-failure`
- 端口 8080，仅局域网、无认证（按你的选择）
- 访问：`http://192.168.75.88:8080`

---

## 6. 建议的实施顺序

1. **能力探测脚本** — 插相机跑一遍，输出完整 config 树与 LV/zoom/AF 支持情况。**先做这个，结果决定后面所有设计。**
2. 环境处理 — 停用 `aircraft-camera.service`、关 USB autosuspend、建 venv 装依赖
3. 相机服务层 — 单线程串行队列 + 长驻会话 + 重连
4. 实时预览 MJPEG
5. 参数读写
6. 拍照 + 缩略图回传
7. 放大对焦（点击对焦 + MFDrive 步进）
8. 延时任务调度器
9. 前端整合（手机竖屏优先）
10. systemd 部署

---

## 7. 待你确认

1. **具体机身型号**（决定放大对焦可行性——最关键）
2. 长时间延时是否有**外接供电**（假电池/AC 适配器）？纯电池跑不了几小时
3. 相机菜单里的**自动关机 / 待机延迟**建议设为最长或关闭，否则 PTP 会话会被机身睡眠掐断
