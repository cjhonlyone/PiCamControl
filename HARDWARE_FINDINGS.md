# D7200 硬件实测结论

`probe.py --live` 在真机上跑出来的结果。**这些是实测值，不是推测**，实现必须按此为准。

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

---

## 4. 当前相机状态（发现的遗留项）

- `capturetarget` = **`Internal RAM`** —— 旧项目 aircraft_camera 设的，
  按需求要改成 `Memory card`（只存卡）
- `imagequality` = `NEF+Normal`（RAW+JPEG）
- `expprogram` = `M`（只读，机身模式盘决定）
- `focusmode` = `Manual`（只读，镜头对焦环开关决定）—— 正好适合手动微调焦
- `imagesize` = `6000x4000`

**注意**：探测过程中我把 `shutterspeed` 从 `Time` 改成了 `0.0080s` 以解禁 LiveView。
若原本是刻意设的 B 门长曝，需要手动改回。ISO 在测试中临时升到 6400 后已复原为 100。

---

## 5. 环境处理记录

- `aircraft-camera.service` 已 `stop` + `disable`（原先常驻占用相机）
- 相机 USB `power/control` = `on`（本已是 on，无需改动）
- 系统 `usbcore.autosuspend=2` **尚未改**；长时间延时前建议加内核参数
  `usbcore.autosuspend=-1`（改 `/boot/firmware/cmdline.txt`，需重启）
- pip 使用清华源
