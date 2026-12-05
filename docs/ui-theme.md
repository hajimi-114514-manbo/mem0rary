# Bonsai UI 外观基线（2026-12-05）

这份记录是**配色与字体**的基线。

> 半透明/磨砂背景的实现在 **[translucent-backdrop.md](translucent-backdrop.md)**，
> 那份文档记录了完整的失败方案清单，改背景前务必先读。

---

## 一、当前生效的配置

### 1. 窗口背景

磨砂效果由 `GlassBackdrop` 控件绘制，**不用窗口级透明度**。

完整实现、参数、以及七个被证伪的方案见 **[translucent-backdrop.md](translucent-backdrop.md)**。

一句话总结：

```python
# glassbackdrop.py
SOURCE = "wallpaper"     # 模糊桌面壁纸，不截屏
CAPTURE_SCALE = 2        # 快照半分辨率
SIGMA = 14.0             # 高斯模糊半径
TINT_ALPHA = 120
```

```python
# app.py
DRAG_OPACITY = 0.20      # 拖动时窗口淡到 20%
```

**为什么不用 `LWA_ALPHA`（真半透明）**：layered 窗口会让 `DWMWA_USE_IMMERSIVE_DARK_MODE` 失效，标题栏变浅色。已实测，两者不可兼得。

### 2. 主题色板

`src/ui/theme.py` → `PALETTES["dark"]`

| 键 | 值 | 用途 |
|---|---|---|
| `window_bg` | `#1a1d24` | 窗口底色 |
| `panel_bg` | `#212530` | 面板（模型/会话） |
| `canvas_bg` | `#0e1015` | 对话区（比面板更暗） |
| `row_bg` | `#252a36` | 列表行、代码块头 |
| `text` | `#c2cad6` | 正文 |
| `text_hi` | `#eef2f8` | 标题、强调 |
| `text_dim` | `#8790a0` | 次要文字 |
| `text_mute` | `#6a7385` | 提示、占位符 |
| `accent` | `#5b8def` | 主色（按钮） |
| `split_handle` | `#2b3040` | 分割线、边框 |

**关键**：这些值全部**不透明**。透明感来自 `setWindowOpacity(0.85)`，不是来自这里的 alpha。

### 3. 字体

```css
font-family: "Microsoft YaHei UI Light", "Microsoft YaHei UI",
             "Segoe UI Variable Text", "Segoe UI", "PingFang SC", sans-serif;
font-size: 13px;
font-weight: 400;
```

`Microsoft YaHei UI Light` 在本机实测存在（`QFontInfo.family()` 精确匹配，非回退）。

标题字重 `500`（不是 `600`，600 在小字号下发硬）。

### 4. 标题栏

`src/ui/app.py` → `showEvent`

```python
darktitle.apply_dark_theme(self,
    caption_rgb=(26,29,36),   # window_bg
    text_rgb=(238,242,248))   # text_hi
```

调用 `DwmSetWindowAttribute` 的 attr 20 和 19（immersive dark）。

**注意**：系统是浅色模式时这两个属性**被忽略**（写入返回 0，但无效果），所以标题栏仍是浅色。要变深必须切系统主题。

---

## 二、失败方案清单

系统主题是浅色（`AppsUseLightTheme = 1`）时，**Mica、Acrylic、
`SetWindowCompositionAttribute`、`DWMWA_CAPTION_COLOR` 全部无效或渲染成浅色**。

四个方案的完整实测数据（含返回值、读回值、视觉效果）见
**[translucent-backdrop.md](translucent-backdrop.md)** 第四节。

一句话提醒：这些属性**写入返回 0 不代表成功**。浅色系统下 35/36 号属性
写入返回 0，`DwmGetWindowAttribute` 读回却是 `E_INVALIDARG`。

## 三、其他已确认的外观事实

| 项 | 值 | 备注 |
|---|---|---|
| 窗口尺寸 | 1335×877 | 默认 |
| 列表行高 | `padding: 8px 12px` | 两行布局需显式高度 |
| 工具按钮 | 24×24 圆形 | `iconRound`，hover 才显底色 |
| 字体渲染 | YaHei UI Light 13px | 已确认存在 |
| 对话区行距 | `line-height: 165%` | QTextEdit 时代；WebEngine 用 1.75 |
| 代码块 | Pygments + 复制按钮 | WebEngine 渲染 |
| 思考块 | `<details>` 可折叠 | 不用 JS，抗重渲染 |

### 图标

`src/ui/icons.py` 用 `QPainter` 画矢量图标（trash / refresh / plus）。

**为什么不用 emoji**：`🗄` 这类字符由系统 emoji 字体渲染，自带彩色（紫色），无法通过样式表改色。

---

## 四、改这些地方时注意

| 文件 | 改什么会影响什么 |
|---|---|
| `theme.py` `PALETTES` | 全部颜色。改完需重启 |
| `app.py` `_enable_transparency` | 窗口透明度 |
| `app.py` `showEvent` | 标题栏、DWM 调用时机 |
| `markdown.py` `full_page` | WebEngine 页面 CSS（对话区外观） |
| `chatview.py` | 消息渲染、思考块、流式 |
| `icons.py` | 圆形图标外观 |

**重启命令**：

```powershell
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -match 'run-ui' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Process 'C:\Users\<你的用户名>\Desktop\Bonsai.lnk'
```

**注意**：不要用 `Get-Process -Name python` 清理（会误杀木偶工作室，它共用 `D:\Python312\python.exe`）。
