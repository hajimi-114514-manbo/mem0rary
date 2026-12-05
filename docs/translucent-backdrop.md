# Bonsai 半透明背景实现（2026-12-05）

记录窗口磨砂背景的最终实现、参数、以及一路上被证伪的方案。**改这块之前请先读完第三节**，那些坑重走一遍要花几个小时。

---

## 一、最终方案

```
桌面壁纸文件
  ↓ 每天一次：cover-fit 到虚拟屏幕尺寸 → OpenCV 高斯模糊 → 烘入 tint → 降到 1/2
  ↓ 存为 data/cache/backdrop-YYYY-MM-DD.png（约 180 KB）
  ↓
启动时读 PNG（不跑模糊）
  ↓
窗口内 GlassBackdrop 控件绘制，按窗口屏幕坐标裁剪
  ↓
拖动时窗口整体淡到 opacity 0.20，松手渐显
```

### 实测数据

| 项 | 值 |
|---|---|
| 首次构建（含模糊） | 约 100 ms |
| 之后启动（读缓存） | 约 80 ms |
| 静止 CPU | 0.78% |
| 拖动 | 淡出动画，无逐帧重算 |
| 缓存体积 | 180 KB |
| 快照分辨率 | 1280×800（虚拟屏幕的一半） |

---

## 二、关键参数

全部在 `src/ui/glassbackdrop.py` → `GlassBackdrop` 类：

```python
SOURCE = "wallpaper"          # 背景源，见下节
EXCLUDE_FROM_CAPTURE = False   # 不排除自身截屏（见第五节）
CAPTURE_SCALE = 2              # 快照降采样倍数，唯一缩放因子
SIGMA = 14.0                   # 高斯模糊半径
TINT = (16, 18, 24)            # 叠加的深色
TINT_ALPHA = 120               # tint 强度，越小背景越亮
ANIM_IN_MS = 120               # 拖动淡出时长
ANIM_OUT_MS = 170              # 松手渐显时长
```

`src/ui/app.py` → `HarnessWindow`：

```python
DRAG_OPACITY = 0.20    # 拖动时窗口停在的不透明度
WINDOW_ALPHA = 1.0     # 未启用，见第四节
```

色板 `src/ui/theme.py` → `PALETTES["dark"]`：

```python
"window_bg": "transparent"   # 由 backdrop 控件提供背景
"panel_bg":  "#232835"
"canvas_bg": "#0e1015"       # 对话区，比面板更暗
"text":      "#c2cad6"
"text_hi":   "#eef2f8"
"accent":    "#5b8def"
```

---

## 三、`SOURCE` 三种模式

这是整块功能的核心开关。

### `"wallpaper"`（当前使用）

读桌面壁纸文件，模糊后作为背景。

- 窗口**可以被任何截图工具正常截取**
- 零持续开销，不截屏
- 壁纸每天更新（Spotlight 轮换），靠缓存键的日期字段自动刷新
- **缺点**：背景永远是壁纸，不是真实桌面。别的窗口拖到 Bonsai 后面，背景不会变

### `"capture"`

实时截屏，模糊后作为背景。

- 背景是**真实桌面**，其他窗口会模糊地透出来
- 需要每次抓屏 40 ms
- **必须同时设 `EXCLUDE_FROM_CAPTURE = True`**，否则拍到自己，模糊会自我反馈
- 排除自身会让窗口从**所有**截图和录屏里消失（见第五节）

### `"none"`

不用任何背景源，窗口自己画纯色 tint。最小开销，但没有磨砂效果。

---

## 四、七个被证伪的方案

系统环境：Windows 11 26200，`AppsUseLightTheme = 1`（浅色模式）。**这个前提是大部分失败的根本原因。**

### ❌ 1. Mica（`DWMWA_SYSTEMBACKDROP_TYPE` = 2）

```python
DwmSetWindowAttribute(hwnd, 38, 2)
```

**结果**：窗口变白，深色文字看不见。

**原因**：Mica 跟随**系统主题**，浅色系统就画浅色。读回 attr 38 返回 `value=2` 说明设置成功了，只是效果是白的。

### ❌ 2. Acrylic（`DWMWA_SYSTEMBACKDROP_TYPE` = 3）

同 Mica，`SYSTEMBACKDROP_TYPE` 所有档位都跟随系统明暗。读回 `value=3` 确认设置成功，画出来是浅色。

### ❌ 3. `SetWindowCompositionAttribute` + `ACCENT_POLICY`

```python
policy.AccentState = 4   # ACRYLICBLURBEHIND
policy.GradientColor = 0x80131211
```

**结果**：API 返回 `True`，**没有任何视觉效果**。Qt 自己的窗口合成覆盖了它。

### ❌ 4. `WA_TranslucentBackground` 直接上

```python
self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
```

**结果**：窗口**完全消失**（`IsWindowVisible` 还是 True，但屏幕上看不见）。

**原因**：这个属性只对 **LAYERED 窗口**有效。普通顶层窗口实测 `exstyle = 0x100`，没有 `WS_EX_LAYERED (0x80000)`。没有分层标志时属性无效；内容全透明后又没有分层窗口合成，结果整窗不可见。

### ❌ 5. 真半透明 `LWA_ALPHA`

```python
ex = GetWindowLongW(hwnd, GWL_EXSTYLE)
SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
SetLayeredWindowAttributes(hwnd, 0, 237, LWA_ALPHA)   # 0.93
```

**这个能用**（实测 alpha 生效、拖动 1.0 ms），但**会让深色标题栏失效**：

```
exstyle 0x80100 (layered) → 标题栏变浅色
exstyle 0x100  (普通)     → 标题栏深色
```

`DWMWA_USE_IMMERSIVE_DARK_MODE` 在 layered 窗口上被 DWM 忽略。**两者不可兼得**，最终选择了保留深色标题栏。

### ❌ 6. `DWMWA_CAPTION_COLOR`（属性 35/36）

浅色模式下写入返回 0，但**读回 `E_INVALIDARG (0x80070057)`**——被静默拒绝了。

### ❌ 7. 每帧截屏 + 每帧模糊

```
每帧模糊窗口区域 1320×800   22.5 ms/帧
```

拖动时每秒几十个移动事件，直接卡死。改成"预模糊一次 + 按坐标裁剪"才可用。

---

## 五、`WDA_EXCLUDEFROMCAPTURE` 的问题与替代

`SOURCE="capture"` 必须排除自身，否则模糊自我反馈。最初用：

```python
SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
```

**这个标记是永久的**，导致 Bonsai 从所有截图工具、录屏软件里彻底消失。

### 替代：`DWMWA_CLOAK`（属性 13）

只在抓屏那一瞬间隐藏，抓完立刻恢复：

```python
def set_cloaked(widget, on):
    v = ctypes.c_int(1 if on else 0)
    return dwmapi.DwmSetWindowAttribute(
        HWND(int(widget.winId())), 13, byref(v), 4) == 0

cloaked = set_cloaked(self._win, True)
try:
    QApplication.processEvents()   # cloak 要等一次合成才生效
    img = capture_screen(...)
finally:
    set_cloaked(self._win, False)  # 必须放在 finally，否则窗口永久不可见
```

实测（红色测试窗口）：

```
未 cloak:   窗口占比 45.1%
cloak 期间: 窗口占比  0.0%    ← 自身截图排除了自己
恢复后:     窗口占比 45.1%
```

cloak 只持续 35–45 ms，外部截图基本不受影响。

**不过当前用的是 `SOURCE="wallpaper"`，完全不截屏，所以这个开关是 `False`。**

---

## 六、每日更新机制

壁纸由 Spotlight 每天轮换，**且会复用同一个文件路径**。缓存键必须包含日期：

```python
sig = {
    "path": 壁纸路径,
    "mtime": 文件修改时间,
    "date": "2026-12-05",      # ← 必需，path/mtime 都可能不变
    "w": 2560, "h": 1600,
    "sigma": 14.0,
    "tint": [16, 18, 24],
    "alpha": 120,
    "scale": 2,
}
```

存到 `data/cache/backdrop-YYYY-MM-DD.png` + 同名 `.json` 存 sig。

**只保留一份**：写入前删掉所有 `backdrop-*.png`，缓存目录不会累积。

手动强制刷新：

```powershell
Remove-Item 'D:\Tools\bonsai-agent\data\cache\backdrop-*.png*' -Force
```

---

## 七、拖动时的表现

### 轮廓方案（已实现但关闭）

`HarnessWindow.OUTLINE_DRAG = True` 时会用 `setMask` 挖空窗口。**在当前配置下效果不好**，因为窗口是原生边框窗口，mask 的环会和 DWM 边框叠加成粗黑边（实测 alpha 214）。

### 当前方案：窗体渐隐

```python
DRAG_OPACITY = 0.20
```

- 按住标题栏 → 120 ms 淡出到 0.20
- 松手 → 200 ms 渐显回 1.0

实现在 `app.py`，靠 `WM_ENTERSIZEMOVE` / `WM_EXITSIZEMOVE` 原生消息：

```python
def nativeEvent(self, etype, message):
    msg = wintypes.MSG.from_address(int(message))
    if msg.message == 0x0231:      # WM_ENTERSIZEMOVE
        self._begin_outline_drag()
    elif msg.message == 0x0232:    # WM_EXITSIZEMOVE
        self._end_outline_drag()
```

淡入**必须先把内容显示出来再启动动画**，否则看到的是"空窗口变亮"：

```python
# 正确顺序
bd.set_outline(False)
bd.setGeometry(...)
for ch in self._hidden_for_drag: ch.show()
self.centralWidget().update()
QApplication.processEvents()      # 让布局完成
self._fade_window(1.0, ms=200)    # 最后才淡入
```

### 渐隐/渐显不能用 QVariantAnimation

实测 `QVariantAnimation` 报 `state=Running` 但只发一次 `valueChanged` 且直接跳到终值，没有中间帧。改用 `QTimer` 手动插值：

```python
def _step_window_fade(self):
    elapsed = (time.monotonic() - self._wfade_t0) * 1000
    t = min(1.0, elapsed / self._wfade_ms)
    eased = 1.0 - pow(1.0 - t, 3)     # ease-out cubic
    v = self._wfade_from + (self._wfade_to - self._wfade_from) * eased
    self.setWindowOpacity(v)
```

---

## 八、窗口外截图/覆盖检测

`SOURCE="capture"` 时，背景快照会过期（别的窗口盖上来后，模糊背景还是旧的）。

### 一开始用的轮询（已废弃）

每 350 ms 枚举 Z 序比较覆盖集合。**问题是延迟**：

```
截图        44 ms
高斯模糊    20 ms
tint+缩放    4 ms
──────────────
重建        68 ms
轮询等待   350 ms   ← 94% 的时间在等
```

### 改为事件驱动

```python
SetWinEventHook(EVENT_OBJECT_LOCATIONCHANGE, ...)   # 窗口移动
SetWinEventHook(EVENT_SYSTEM_FOREGROUND, ...)       # 获得焦点
SetWinEventHook(EVENT_OBJECT_SHOW / HIDE, ...)      # 显示/隐藏
```

**关键坑**：`SetWinEventHook` 必须显式声明 `argtypes`：

```python
user32.SetWinEventHook.restype = wintypes.HANDLE
user32.SetWinEventHook.argtypes = [
    wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
    _WINEVENTPROC, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
```

不声明的话，句柄按 32 位处理，调用**返回一个看起来正常的句柄，但回调永远不会被调用**——钩子看起来装好了，实际收不到任何事件。这个坑排查了很久。

加了 180 ms 防抖（拖动一个窗口会触发上百次 `LOCATIONCHANGE`）。

---

## 九、踩过的其他坑

### 坐标换算：缩放因子重复叠加

`CAPTURE_SCALE` 在截图时用一次，如果 `snapshot()` 里再缩一次，总缩放变成 4 倍，但 `paintEvent` 只按 2 倍换算 → 图只占左上 1/4。

**现在只有一个常量 `CAPTURE_SCALE`，截图、快照、坐标换算全部用它。**

### 窗口越界时背景变黑

窗口一半在屏幕外时，`src` 矩形裁剪后变小，但 `drawPixmap` 把它拉伸铺满整个窗口 → 位置错位、比例失真。

正确做法是算出可见的子矩形，按 1:1 画：

```python
full = QRect(px, py, w, h)
src = full.intersected(self._snap.rect())
if src.isEmpty():
    p.fillRect(self.rect(), self._tint)   # 完全在屏幕外，画纯色
    return
dx = src.x() - px
dy = src.y() - py
dst = QRectF(dx / k, dy / k, src.width() / k, src.height() / k)
p.drawPixmap(dst, self._snap, QRectF(src))
```

### `mapToGlobal` 在窗口未显示时返回占位值

```
mapToGlobal: (-21333, -21333)
```

窗口还没完全显示时 Qt 返回这个值，导致 `src` 为空、画面全黑。改用 `frameGeometry()` 计算。

### `QTextEdit` 的半透明色写死了

样式里是 `rgba(13,15,20,0.57)`，不读 `canvas_bg`，改色板对它无效。现在改成 `{canvas_bg}`。

---

## 十、改这些地方时注意

| 文件 | 作用 |
|---|---|
| `glassbackdrop.py` | 背景模糊、坐标裁剪、桌面事件监听 |
| `wallpaper.py` | 壁纸读取、磁盘缓存、每日刷新 |
| `app.py` `_begin_outline_drag` / `_end_outline_drag` | 拖动时的渐隐/渐显 |
| `theme.py` `PALETTES` | 全部颜色，改完需重启 |

**重启命令**：

```powershell
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -match 'run-ui' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Process 'C:\Users\<你的用户名>\Desktop\Bonsai.lnk'
```

**不要**用 `Get-Process -Name python` 清理——木偶工作室共用 `D:\Python312\python.exe`，会误杀。

---

## 十一、如果你想要"真玻璃"

即背景是真实桌面而不是壁纸，需要接受这些代价：

```python
# glassbackdrop.py
SOURCE = "capture"
EXCLUDE_FROM_CAPTURE = True
```

| 代价 | 说明 |
|---|---|
| 每次抓屏 40 ms | 启动、窗口覆盖变化、壁纸更新时触发 |
| cloak 期间可能丢帧 | 录屏时每 350ms 可能丢 1–2 帧 |
| 需要事件监听 | 否则背景会停在过期状态 |

如果想彻底解决截图问题，只能改成**无边框窗口 + 独立阴影窗口**：

- `FramelessWindowHint`
- 自绘标题栏
- 独立顶层窗口画阴影（不受 `windowOpacity` 影响）

这样能做到"阴影保留、内容淡出、可被截图"，但标题栏拖动、窗口缩放、最大化全都要自己实现，工作量大一个数量级。
