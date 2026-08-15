# D7200 硬件实测结论

`tools/probe.py --live` 在真机上跑出来的结果。**这些是实测值，不是推测**，实现必须按此为准。

机身：Nikon D7200，固件 V1.04
运行时：python-gphoto2 2.6.4 + **libgphoto2 2.5.34**（wheel 自带，比系统的 2.5.31 新）
配置项总数：369

---

## 1. 关键功能实测

| 功能 | config | 实测结果 |
|---|---|---|
| 实时预览 | `viewfinder` | ✅ toggle 0/1 |
| **硬件放大** | `liveviewimagezoomratio` | ✅ `Entire Display / 25% / 50% / 100% / 200%` |
| 点击对焦 | `changeafarea` | ✅ **只写 action**，格式 `"XxY"`，**传感器坐标系** |
| 自动对焦 | `autofocusdrive` | ✅ toggle |
| 手动微调焦 | `manualfocusdrive` | ✅ **range 类型 −32767..32767 step 1**（非 Near/Far 单选） |
| 存储位置 | `capturetarget` | ✅ `Internal RAM` / `Memory card` |
| 参数 | `iso`(25) `shutterspeed`(55) `f-number`(17) `exposurecompensation`(31) `whitebalance`(9) `imagequality`(7) `imagesize`(3) `focusmode`(5) `expprogram`(10) | ✅ 全部可用 |
| 电量 | `batterylevel` | ✅ 读到 80% |
| 测光 | `meteringmode` | ❌ **不存在**（D7200 未暴露，UI 里去掉） |

LiveView 专有项：`liveviewsize` = `QVGA`/`VGA`、`liveviewafmode`、`liveviewaffocus`、`liveviewprohibit`（只读诊断）

---

## 2. LiveView 性能（实测）

- **分辨率 640x424**（全画面，3:2）；放大档位下变 **640x480**（4:3 传感器窗口）
- **真实帧率 41.6 fps**，平均帧 32 KB
- `capture_preview()` 单次调用约 **6.4 ms** → 极限 155 calls/s
- **但 155 calls/s 里只有 41.6 帧是新的，73% 是重复帧**

> **设计结论**：不要死循环抓帧。按 ~30 Hz 轮询即可拿到几乎全部新帧，省下 3.7 倍的 USB 与 CPU 开销。推流给浏览器再按需限帧。

---

## 3. 三个必须绕开的坑（都已实测踩到）

### 3.1 Bulb/Time 档会禁止 LiveView
初次探测 LV 全部失败，报 `[-1] Unspecified error`。相机自己给出了原因：

```
liveviewprohibit = 'Live View prohibit conditions: Bulb warning'
```

`shutterspeed` 当时是 `Time`（B 门）。改成 `0.0080s` 后立刻变成
`Liveview should not be prohibited`，LV 正常启动。

> **实现要求**：启动 LV 前先读 `liveviewprohibit`，若被禁止就把相机给出的原因原样显示到网页上，而不是抛一个没信息量的 `-1`。

### 3.2 CameraFile 生命周期 —— 会读到已释放内存
这样写会拿到**垃圾数据**（开头是 `7f00...` 指针，无 JPEG SOI 标记）：

```python
d = bytes(memoryview(cam.capture_preview().get_data_and_size()))   # 错！
```

CameraFile 是临时对象，拷贝完成前就被回收。正确写法是保持引用存活：

```python
cf = cam.capture_preview()
d  = bytes(cf.get_data_and_size())   # cf 仍存活
del cf
```

> 这个 bug 一度让我测出 89 fps 的假数据（在给垃圾内存算哈希）。修正后才是真实的 41.6 fps。

### 3.3 changeafarea 用传感器坐标，不是 LV 坐标
`changeafarea` 是**只写 action**，回读恒为 `'0x0'`，无法用回读验证。

用 200% 放大窗口的落点做验证（亮度统计），结论明确：

| 设定值 | 坐标系假设 | 200% 窗口亮度 | 判定 |
|---|---|---|---|
| `280x290` | LV 图像 640x424 | max=92, σ=11.3 | ❌ 没动，仍是暗天空 |
| `320x240` | LV 图像 | max=90, σ=11.3 | ❌ 没动 |
| **`2625x2740`** | **传感器 6000x4000** | **max=255, σ=26.2** | ✅ **城市灯光进框** |

视觉确认：200% 下能分辨出单个灯具，全画面里它们只是几像素的小点。**真硬件放大成立。**

> **实现要求**：浏览器点击坐标需从 LV 帧尺寸换算到传感器空间
> `sx = cx / lv_w * 6000`，`sy = cy / lv_h * 4000`，再以 `f"{sx}x{sy}"` 下发。
> 6000x4000 应从 `imagesize` 动态读取，不要写死。

### 3.4 manualfocusdrive 有隐藏前置条件：liveviewaffocus 必须是 AF-S
初次实现时 MFDrive 六次调用全部报 `[-1] Unspecified error`。逐档实测
`liveviewaffocus` 后找到原因：

| `liveviewaffocus` | MFDrive 结果 |
|---|---|
| **`Single-servo AF`** | ✅ **可用** |
| `Full-time-servo AF` | ❌ `-110 I/O in progress`（机身连续对焦中，恒忙） |
| `Manual Focus (selection)` | ❌ `-1` |
| `Manual Focus (fixed)`（相机原设置） | ❌ `-1` |

> **实现要求**：下发 MFDrive 前先把 `liveviewaffocus` 切到 `Single-servo AF`
> （`ops._ensure_mf_ready`）。注意 `focusmode` 是只读的 `Manual`（机身/镜头
> 拨杆决定），但它**不**妨碍 MFDrive —— 只要 LV 对焦模式是 AF-S 即可。

顺带确认：`autofocusdrive` 在 `Manual Focus (fixed)` 下也能返回成功。

### 3.5 issue #135 的 set_changed 解法在 D7200 上确认有效
加上 `w.set_changed(1)` 后，连续三次下发**相同**的 `100`（以及三次 `-100`）
全部成功，不再出现"只有第一次生效"。

### 3.6 -113 不是致命错误，是"镜头到行程末端"
手动对焦持续往一个方向步进，到达镜头对焦行程末端时返回
`[-113] GP_ERROR_CAMERA_ERROR`。

最初把 `-113` 放进了 `FATAL_CODES`，于是每次撞到对焦极限都会拆掉整个 USB 会话
重连一次，LV 被白关掉，后续几步全部报 `-1`（因为 MFDrive 需要 LV 开着）。

实测确认这是行程末端而非会话故障：

| 步进序列 | 结果 |
| --- | --- |
| `+500` × 8 | 8 次全部 `-113`，但会话与 LV 始终存活 |
| `-500` × 3 | 全部成功 |
| 紧接 `+500` × 2 | 全部成功（退回来之后又能往前走了） |

> **结论**：`-113` 表示"这条命令相机不干"，会话本身是好的。移出 `FATAL_CODES`。
> 会话真的死了的话，下一条命令会返回 IO 层错误（-7/-52/-53），届时再重连即可。
> 现在 `FATAL_CODES` 只含 `GP_ERROR_IO` / `IO_USB_CLAIM` / `IO_USB_FIND` / `TIMEOUT`。
> 前端把 `-113` 显示为"已到对焦行程末端"。

### 3.7 LV 分辨率可从 JPEG SOF 直接读出
`lv_resolution` 用手写的 SOF marker 解析（`camera._jpeg_dims`）得到 `640x424`，
与 `liveviewsize=VGA` 一致，不必为了读个宽高去解码整帧。

### 3.8 autofocusdrive 在本机当前配置下合不上焦（未解决）

`autofocusdrive` 在本次测试中**基本总是**返回 `[-1] Unspecified error`。
逐个 `liveviewaffocus` 模式都试过（每轮都重开 LV 排除残留状态）：

| liveviewaffocus | 回读 | focusmode | AF 驱动 | MF 驱动 |
| --- | --- | --- | --- | --- |
| Single-servo AF | ✅ 生效 | AF-S | `-1` | **OK** |
| Full-time-servo AF | ✅ 生效 | AF-F | `-1` | `-110` |
| Manual Focus (fixed) | ❌ 没写进去 | — | `-1` | `-110` |
| Manual Focus (selection) | ❌ 没写进去 | — | `-1` | `-110` |

整个会话里 `autofocusdrive` 只成功过一次（在一次断线重连刚结束、相机处于默认
状态时），之后无论怎么组合都失败。两个 Manual Focus 模式还出现了**设置不生效**
（回读仍是 Full-time-servo AF）。

> **判断**：最可能是**镜头上的 AF/M 开关拨在 M**——此时机身根本无法驱动对焦马达，
> 而 `manualfocusdrive` 走的是另一条通路所以照常可用。次可能是当前场景（夜景）
> 反差不足导致合焦失败。这两种情况机身都只回 `-1`，与"指令不支持"共用一个错误码，
> **无法从软件侧区分**，也无法远程确认镜头开关的物理位置。
>
> 处理方式：不假装它能用。`ops.autofocus` 把 `-1` 翻译成可操作的提示（提醒检查
> AF/M 开关与场景反差），并说明手动对焦步进不受影响。等能碰到相机时拨到 AF 再复测。
>
> **放大对焦的主路径（手动步进）不依赖 AF，已验证可靠。**

### 3.9 失败的 AF 会卡住后续的 MFDrive，重开 LV 可解

一次失败的 `autofocusdrive`（3.8）会在机身里留下**没结束的对焦操作**：此后
`manualfocusdrive` 一直回 `[-110] I/O in progress`，连试多次都不会自行恢复。

```
AF -> -1（失败）
MF -> -110    MF -> -110    MF -> -110      # 卡住，不自愈
停 LV / 开 LV
MF -> OK      MF -> OK      MF -> OK        # 解开了
```

`focusmode` 此时仍是 `AF-S`，即 `_ensure_mf_ready` 的前置条件是满足的，
所以不是模式问题。

> 处理方式：`ops.manual_focus` 捕获 `-110`，自动停/开一次 LV 再重试一次
> （约 2.5s，只在真撞上时才付这个代价；LV 本来就关着则不重试，直接抛出）。
> 四个分支都用假 worker 验证过：一次失败→自愈成功、连续两次→正确抛出、
> LV 关着→不重试、正常路径→不碰 LV。

### 3.10 LiveView 开启时会改变参数的 readonly 标志与读数

**LV 开着时**：
- `expprogram` 从 `readonly=True` 变成 **可写**（于是能被误改；测试中就把 M 改成了 P）
- `shutterspeed` / `f-number` 变成 `readonly=True`，且读到的是**实时测光值**
  而不是设定值（夜景下读到 `8.0000s` / `f/5.6`）

**LV 关掉后全部自动恢复**：`expprogram` = `M`（只读）、`shutterspeed` = `0.0080s`、
`f-number` = `f/10`，与开 LV 之前一致。也就是说 LV 期间的读数是瞬时测光，不是被改坏了。

> 影响：
> 1. `readonly` 不是固定属性，随机身状态变。前端把只读项渲染成纯文本，因此同一项
>    在开/关 LV 时的显示形态会变——这是如实反映相机，不是 bug。
> 2. 别在 LV 开着时判断"这个参数是否可改"，也别拿 LV 期间的快门/光圈读数当设定值。
> 3. LV 开着时 `expprogram` 可写，误触就会把 M 改成 P，进而让机身重新测光。
>    在 LV 期间改曝光模式要格外小心。

---

### 3.11 从卡上取照片：三档代价差 3 个数量级

远程看片的全部设计都是这几个数逼出来的（实测，D7200 + USB 2.0 + Pi）：

| 操作 | 数据量 | 耗时 |
| --- | --- | --- |
| 缩略图 `GP_FILE_TYPE_THUMBNAIL` | ~1.1KB | 12ms |
| **NEF 内嵌 6000x4000 预览**（部分读 1MB） | 471KB | **50ms** |
| JPEG 原图 | 3.4MB | 0.15s（≈23 MB/s） |
| NEF 原图 | 23MB | 1.05s |
| 列一次目录（803 文件） | — | 18.8s（首次，之后 libgphoto2 有缓存） |
| 列一次目录（1427 文件） | — | 34.3s |

两条结论：

1. **绝不在启动时扫卡**。18~34s 的阻塞会把整个界面拖死，而且卡越满越慢。相册
   因此只索引本次会话拍的照片。同理，判断 RAW 兄弟文件是否存在也不能用
   `file_get_info`——它会触发整目录扫描（实测 18.8s），改用读 `imagequality` 推断。
2. **看大图走内嵌预览，不拉原图**。省 46 倍数据量，且 6000x4000 已是全分辨率，
   看构图与合焦毫无损失。

**NEF 里的内嵌 JPEG 分布**（D7200，用 `ffd8ffdb`/`ffd8ffe` 扫出来的）：

| 偏移 | 尺寸 |
| --- | --- |
| 42272 | 640x424 |
| 133632 | 1620x1080 |
| **403456** | **6000x4000** |

实现上从 offset 393216 起读 1MB 窗口，在里面找最大的**完整**（有 `ffd9` 结尾）
JPEG。偏移不是标准，换机型会变，所以抽取失败时静默退回缩略图而不是报错。

**`file_read` 的坑**：签名是 `cam.file_read(folder, name, type, offset, buf)`，
`buf` 必须是**可写的 buffer 视图**。直接传 `bytearray` 会静默读回全零（不报错！），
必须写成 `memoryview(bytearray(n))`。返回值是实际读到的字节数（int）。

---

### 3.12 手动对焦有最小步长：|steps| < 10 机身会拒绝

`manualfocusdrive` 的 range 是 `-32767..32767`，但**小步长不是都能用**。实测
（每档反复多轮，结果稳定可复现）：

| 步长 | 结果 |
| --- | --- |
| ≤ 6 | **永远**返回 -113，一次都不成功 |
| 7 ~ 9 | 只有一个方向能用（`+7` 连续 15 次成功，`-7` 20 次全失败），不可靠 |
| ≥ 10 | 双向稳定，连续 30 次全部接受 |

且 10 是**真的在动焦**，不是被接受后空转：30 次 `+10` 让预览的拉普拉斯方差
从 87.0 升到 108.6，随后一次 `-300` 回到 81.0。

> 影响：最小可用步长是 **10**，比原先界面上写死的 50 细 5 倍。前端档位设
> `10 / 25 / 50 / 200 / 1000`；`ops.manual_focus` 里用 `MIN_FOCUS_STEP = 10`
> 直接挡掉更小的值——否则用户会看到"已到对焦行程末端"这种完全不对的解释
> （机身对"步长太小"和"撞到行程末端"复用了同一个 -113）。

连续步进的速率：不加节流时前端能跑到约 28 步/秒，按住 3 秒就走完整个对焦行程。
所以长按做了节流（首步后 350ms 才开始重复，之后 90ms 一步），且每一步都等上一步
返回，不并发压相机。

---

## 4. 当前相机状态（发现的遗留项）

- `capturetarget` = **`Internal RAM`** —— 旧项目 aircraft_camera 设的，
  按需求已改成 `Memory card`（只存卡）
- `imagequality` = `NEF+Normal`（RAW+JPEG）
- `expprogram` = `M`（只读，机身模式盘决定）
- `focusmode` = `Manual`（只读，镜头对焦环开关决定）—— 正好适合手动微调焦
- `imagesize` = `6000x4000`

**注意**：探测过程中我把 `shutterspeed` 从 `Time` 改成了 `0.0080s` 以解禁 LiveView。
若原本是刻意设的 B 门长曝，需要手动改回。ISO 在测试中临时升到 6400 后已复原为 100。

**相对用户原始设置，仅剩两处改动**（其余都已复原并核对过）：

| 项 | 原值 | 现值 | 原因 |
| --- | --- | --- | --- |
| `shutterspeed` | `Time`（B 门） | `0.0080s` | B 门会禁止 LiveView（3.1），不改就没法做预览/对焦 |
| `capturetarget` | `Internal RAM` | `Memory card` | 需求是只存相机卡 |

测试中途 `expprogram` 被误改成 `P`（因为 LV 开着时它变成可写，见 3.10），
已改回 `M` 并确认 `shutterspeed` / `f-number` / `iso` 都回到原值。

**测试产生的照片**：卡上原有 2197 张（最后一张 DSC_4130）。功能验证过程中新增
DSC_4131 ~ DSC_4155（单张拍摄、延时测试、相册取图验证），共 25 张，可自行删除。

### 拍摄耗时（实测）

| 场景 | 耗时 |
| --- | --- |
| 连接后第一张 | ~20s（原因未完全查清；延时调度器的"跳过错过时刻"会吸收它） |
| 稳态裸拍摄 | 2.3s（RAW+JPEG 34MB） |
| 走 Web 的单张 | ~6.4s（含停 LV 0.4s + 重开 LV 1.0s + 取缩略图） |
| 取缩略图 | 几乎免费，160x120 JPEG 约 1.1KB |

延时实测：间隔 5s / 3 张，实际落在 `:38 :43 :48`，间隔精确到秒。

---

## 5. 环境处理记录

- `aircraft-camera.service` 已 `stop` + `disable`（原先常驻占用相机）
- 相机 USB `power/control` = `on`（本已是 on，无需改动）
- 系统 `usbcore.autosuspend=2` **尚未改**；长时间延时前建议加内核参数
  `usbcore.autosuspend=-1`（改 `/boot/firmware/cmdline.txt`，需重启）
- pip 使用清华源
