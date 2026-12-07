# Bonsai UI 侧架构

> 2026-12-06
> 仓库：https://github.com/hajimi-114514-manbo/mem0rary
> 规模：16 个文件，6119 行，229 KB

---

## 零、一句话概括

PySide6 单窗口应用，`QWebEngineView` 做聊天渲染，Win32 API 做窗口外观，
`QThread` 跑后台任务。**核心难点不在布局，在三个地方**：

1. **流式渲染与异步渲染的竞态** —— 见第四节
2. **Windows 窗口外观的 API 组合限制** —— 见第五节
3. **单窗口承担 57 个方法** —— 见第七节

---

## 一、模块划分

```
src/ui/
  run-ui.py           135 行    入口：先改应用模式，再建 QApplication
  app.py             2020 行    主窗口 + BgWorker + Panel + ImageLineEdit
  worker.py           542 行    TaskWorker：跑一轮任务，发信号
  chatview.py         345 行    ChatView：WebEngine 渲染 + 流式
  markdown.py         335 行    Markdown → HTML，代码高亮
  theme.py            354 行    两套色板 + QSS
  glassbackdrop.py    817 行    磨砂背景 + 桌面事件监听
  wallpaper.py        336 行    壁纸读取、模糊、磁盘缓存
  darktitle.py        399 行    深色标题栏 / 系统backdrop（多数失败）
  icons.py            156 行    图标生成
  appmode.py           89 行    强制深色模式（必须在 QApplication 之前）
  blurbackdrop.py     289 行    纯 Qt 模糊（Windows 下无效果，退路）
  diag.py  smoke.py  shot.py  test_responsive.py    调试工具
```

### 依赖方向

```
run-ui → appmode → (强制深色)
       → app ──→ worker ──→ core/memory/tools
             ├→ chatview ──→ markdown
             ├→ glassbackdrop ──→ wallpaper
             ├→ darktitle
             └→ theme（被所有模块读色板）
```

`theme.py` 是被依赖的叶子节点，没有反向依赖。改色板不需要动任何逻辑。

---

## 二、启动顺序（顺序有硬要求）

```python
# run-ui.py
appmode.force_dark()        # 必须最先：uxtheme ordinal 135
app = QApplication(sys.argv)
app.setStyleSheet(theme.qss())
btn = icons.make_app_icon() # 图标在 QApplication 之后
win = app.HarnessWindow()
win.show()
```

### 为什么 `force_dark` 必须在 `QApplication` 之前

`uxtheme.dll` 的序号 135 是 `SetPreferredAppMode(int)`，序号 136 是
`AllowDarkModeForApp(bool)`。这两个必须在 Qt 初始化窗口类之前调用，否则
Qt 已经把窗口类注册成浅色，改不回来。

```python
# appmode.py
ordinal135(2)    # 2 = ForceDark
```

不是文档化的 API，是逆向出来的。Windows 11 各版本都要重新验证。

---

## 三、线程模型

三个 worker 并存，**这是并发风险的来源**。

| Worker | 类型 | 职责 | 生命周期 |
|---|---|---|---|
| `TaskWorker` | QThread | 跑一轮任务（调模型 + 工具） | 每轮新建 |
| `BgWorker` | QThread | 后台杂务（切换模型、卸载、OCR、dream） | 用完即弃，5 处调用 |
| `_snap_worker` | QThread | 壁纸模糊快照 | 启动时一次 |

### 信号流

```
TaskWorker.thought      → on_thought      → ChatView 渲染
TaskWorker.tool_done    → chat.add_tool
TaskWorker.finished_ok  → on_task_done    → 复位 UI、记 session
TaskWorker.failed       → on_task_failed
```

**注意 `on_thought` 和 `on_task_done` 都曾渲染同一份文本** —— 这是重复显示
bug 的根源（已修）。现在的分工是：

- `on_thought` 负责**内容**
- `on_task_done` 负责**状态**（复位按钮、记 session、刷新侧栏）

### 记忆模块级的并发风险

记忆路径是模块级全局变量。三个 worker 并行时，两个不同会话会互相覆盖：

```
线程 A: set_session("A")
线程 B: set_session("B")
线程 A: write_decision(...)   ← 写进了 B 的目录
```

现在靠 `memory_store._SESSION_LOCK` 在**整轮任务期间**持有。这是过渡方案，
见 `memory-architecture.md` 第十二节。

---

## 四、聊天渲染：一个 QWebEngineView 里的流式

### 为什么用 WebEngine 而不是 QTextBrowser

需要 Markdown、代码高亮、表格、复制按钮。`QTextBrowser` 对 Markdown 支持
有限，代码块样式难做。

代价：WebEngine 是**独立的 Chromium 进程**，渲染是异步的，页面加载完成前
注入的 JS 会丢失。

### 透明背景的三层设置

只设一层不够：

```python
# 1. Qt 层
view.setAttribute(Qt.WA_TranslucentBackground)
# 2. WebEngine 层
view.page().setBackgroundColor(Qt.transparent)
# 3. HTML 层
body { background: transparent; }
```

少任何一层，磨砂背景都会被白色挡住。

### 流式渲染的三个设计

#### 1. `begin_stream` 不能等 `_rerender`

```python
def begin_stream(self):
    self._live = ""
    if self._ready:
        # 用 JS 直接把 live 块写进 DOM，不等完整渲染
        js = "(function(){...})()"
```

`_rerender()` 是**延迟到下一个事件循环**的（避免阻塞）。所以第一批 delta
到达时页面里还没有 `pre.live`，JS 早退，流式看起来是死的。

修法：**立即用 JS 插入占位元素**，不等渲染。

#### 2. `append_stream` 每帧只刷一次

```python
def append_stream(self, piece):
    self._live += piece
    if getattr(self, "_flush_pending", False):
        return          # 已排队，不重复
    self._flush_pending = True
    def flush():
        self._flush_pending = False
        # 用 setInterval(0) 推迟到下一帧
```

模型每个 token 都发一次信号。直接每次写 DOM 会卡死，所以合批。

#### 3. `end_stream` 必须再推迟一帧

```python
def end_stream(self):
    # 把流式文本折叠成正式消息
    if self._ready:
        self.page().runJavaScript(...)
```

注释写得很明白：

> 渲染长回答会同步重建整个文档，在信号处理函数里做这件事会阻塞随后的
> UI 更新——窗口在答案到达很久之后还停在「等待模型」。

所以折叠渲染再延一帧。

#### 4. 复制按钮必须由 Python 写剪贴板

**现象**：点代码块的「复制」，按钮变成「已复制」，粘贴出来是空的。

两个独立缺陷叠在一起：

**缺陷一：`document.execCommand('copy')` 在 QtWebEngine 里恒返回 False。**

实测（读 `QClipboard` 验证）：

```python
v.page().runJavaScript("...execCommand('copy')...", lambda r: print(r))
# 输出：False
print(app.clipboard().text())
# 输出：''            ← 剪贴板根本没变
```

按钮文字变了，剪贴板没变。**反馈存在，效果不存在**——这是最坏的一种失败，
因为它会让人以为已经复制好了。

**缺陷二：监听器只覆盖首屏。**

```javascript
document.querySelectorAll('.copybtn').forEach(b => b.addEventListener(...))
```

这行在页面加载时执行一次。之后流式追加的消息里的按钮**从未被绑定**。
而回答基本都是流式到达的，所以实际影响面是「几乎所有代码块」。

**修法**：把剪贴板写入移到 Python 侧。

```javascript
// 页面只记录，不复制
window.__pending_copy = null;
document.addEventListener('click', function (e) {
    var b = /* 向上找 .copybtn */;
    if (!b) return;
    window.__pending_copy = b.getAttribute('data-code') || '';
});
```

```python
# ChatView 每 200ms 轮询一次
def _drain_clipboard(self):
    def got(value):
        if value:
            QApplication.clipboard().setText(value)
    self.page().runJavaScript(
        "(function(){var v=window.__pending_copy;"
        "window.__pending_copy=null;return v;})()", got)
```

**为什么 200ms**：低于人能感知的延迟阈值；而且轮询只是一次 `runJavaScript`，
不做任何 DOM 操作。

**为什么用事件委托**：`_rebuild_page()` 在切换会话时替换所有节点，
逐元素绑定的监听器会全部丢失——工具卡片的展开动效也踩过同一个坑。

---

## 五、窗口外观：Windows API 的实际限制

这一节记录的是**实验结论**，不是推测。完整失败清单见
`translucent-backdrop.md`。

### 5.1 深色标题栏与真半透明互斥

```
exstyle 0x80100 (WS_EX_LAYERED)  → 标题栏变浅色
exstyle 0x100   (普通)            → 标题栏深色
```

`DWMWA_USE_IMMERSIVE_DARK_MODE` 在 layered 窗口上被 DWM 忽略。

**最终选择**：保留深色标题栏，放弃 `LWA_ALPHA` 真半透明。磨砂效果完全靠
`GlassBackdrop` 控件自绘。

### 5.2 系统材质跟随系统主题

`Mica`(38=2) / `Acrylic`(38=3) / `SetWindowCompositionAttribute` 在浅色系统
（`AppsUseLightTheme=1`）下全部画出浅色。

更隐蔽的是：**写入返回 0 不代表生效**。`DWMWA_CAPTION_COLOR`(35) 写入返回 0，
`DwmGetWindowAttribute` 读回 `E_INVALIDARG (0x80070057)`。

### 5.3 磨砂背景的实现路径

```
桌面壁纸
 ↓ cover-fit 到虚拟屏幕
 ↓ OpenCV 高斯模糊（sigma 14）
 ↓ 降采样（CAPTURE_SCALE = 2）
 ↓ 存 data/cache/backdrop-YYYY-MM-DD.png
 ↓
GlassBackdrop 控件按窗口屏幕坐标裁剪绘制
```

**不用实时截屏**。早期版本用 `SetWindowDisplayAffinity` 排除自身后截屏，
结果窗口从所有截图工具里永久消失——用户无法截图自己的应用。

现在用壁纸，代价是背景不随其他窗口变化，收益是窗口可被正常截图。

### 5.4 拖动时的处理

```python
def nativeEvent(self, etype, message):
    msg = MSG.from_address(int(message))
    if msg.message == 0x0231:      # WM_ENTERSIZEMODE
        self._begin_outline_drag()  # 淡到 DRAG_OPACITY = 0.50
    elif msg.message == 0x0232:     # WM_EXITSIZEMOVE
        self._end_outline_drag()    # 内容先恢复，再淡回 1.0
```

**淡入顺序有要求**：先把隐藏的内容显示出来、`processEvents()` 让布局完成，
**最后**才启动透明度动画。否则看到的是「空窗口变亮」。

### 5.5 打开时窗口会被销毁重建（WebEngine 的隐性副作用）

**现象**：启动时先闪出一个窗口，它消失，然后才是真正的窗口。

**怎么查出来的**：这一条用任何 Qt 层面的检查都发现不了，因为窗口重建之后
`winId()` 仍然有效，看起来一切正常。轮询 100ms 也抓不到——那个窗口只活了 48ms。
必须用 Win32 的 `SetWinEventHook` 监听 `EVENT_OBJECT_CREATE / DESTROY / SHOW / HIDE`：

```
hwnd=73729508  CREATE → SHOW → HIDE → DESTROY    （活了 48ms）
hwnd=73795044  CREATE → SHOW                      （真正的窗口）
```

**两个不同的句柄**。窗口被销毁并重建了，不是布局抖动，也不是动画问题。

**根因**：`QWebEngineView` 惰性启动渲染进程。如果这个启动发生在窗口已经映射
之后，Qt 会隐藏窗口并重建原生句柄，以便挂载合成器表面。最小复现：

| 窗口内容 | 重建次数 |
|---|---|
| 只有 QLabel | 0 / 3 |
| 含 QWebEngineView（不调 setHtml） | **3 / 3** |

和 `setHtml`、透明度、动画都无关。

**修法**：让引擎在窗口可见之前就开始渲染。

```python
w.setWindowOpacity(0.0)
w.move(-32000, -32000)      # 移到任何显示器之外
w.show()                    # 让引擎开始渲染
while not w.chat._ready and elapsed < 1200:
    qapp.processEvents()    # 实测 139 ms 就绪
w.move(原位置)
w.setWindowOpacity(1.0)
```

**两个试错方向，都记下来避免重来**：

1. **把首次加载推迟到 showEvent 之后** → 更糟。引擎初始化往后挪，
   重建照旧发生，只是时间点更靠后。
2. **只泵事件循环、不映射窗口** → 引擎根本不启动。
   实测 4001 轮事件处理只花了 34ms，`_ready` 仍是 False。

**验证**：整个启动过程只有一个句柄（`CREATE → SHOW → HIDE → SHOW …`
全在同一個 hwnd 上），且 900ms 后主窗口 `winId()` 未变。

> 反复的 SHOW/HIDE 是移动窗口造成的，用户看不到；关键在于句柄从未改变。

---

## 六、主窗口内部结构

`HarnessWindow` 的逻辑分区（57 个方法）：

| 前缀 | 数量 | 职责 |
|---|---|---|
| `on_*` | 22 | 信号处理 / 按钮响应 |
| `_*` | 20 | 内部辅助（淡入、快照、空闲检测） |
| `refresh_*` | 3 | 重绘侧栏（会话列表、模型状态） |
| 其他 | 12 | 生命周期、状态栏 |

### 布局

```
QMainWindow
└ centralWidget
  └ GlassBackdrop（磨砂背景，全窗口）
    └ QHBoxLayout
      ├ 左栏（固定宽）
      │  ├ Panel「模型」 → 切换 / 卸载 / 思考等级 / 新建会话
      │  └ Panel「会话」 → 列表（单击切换、双击重命名、右键删除）
      ├ 中间 ChatView（WebEngine，可拉伸）
      └ 右栏（可折叠）
         ├ Panel「工具」 → 开关
         └ 日志视图
```

### 侧栏折叠

右栏宽度用动画过渡，折叠时窗口最小宽度也跟着变。**这里曾经有个 bug**：
折叠后窗口仍保持展开时的最小宽度，导致右侧出现大片空白。

### 空闲卸载

```python
IDLE_UNLOAD_SECONDS = 300      # 5 分钟
_idle_timer.setInterval(15_000)  # 每 15 秒粗查一次
```

`note_activity()` 在 10 个入口被调用（发送、切换会话、点按钮……）。

粗查而不是精确定时：不需要秒级精度，15 秒一次的开销可忽略。

---

## 七、已知问题

### 7.1 `HarnessWindow` 太胖（2020 行 / 57 方法）

**现状**：布局、信号、状态管理、Win32 交互、空闲检测全在一个类里。

**问题**：

- 任何改动都要在这个文件里定位
- 无法单独测试（要建整个窗口）
- 方法名前缀只是约定，没有强制边界

**可能的拆法**：

| 拆出的类 | 职责 | 风险 |
|---|---|---|
| `WindowChrome` | 深色标题栏、拖动淡出、nativeEvent | 低，边界清晰 |
| `IdleManager` | 空闲计时 + 卸载 | 低，独立 |
| `SidebarController` | 两个 Panel 的刷新 | 中，与状态耦合 |
| `TaskController` | worker 生命周期、信号 | 高，涉及所有交互 |

前两个是低风险重构，后两个牵动面大。

**我的判断**：现在拆的收益不明显——代码能跑，功能稳定，拆完只是更好看。
但如果要继续加功能，2020 行会越来越难受。

### 7.2 主题切换是半成品

`theme.py` 支持 `set_mode("light"/"dark")`，`PALETTES` 有两套。但：

- 切换后 `GlassBackdrop` 的 tint 不会变
- WebEngine 的 HTML 色板只在 `_palette()` 里读一次
- 实际只用深色

**现状**：能切，但切换后外观不一致。要么补完，要么删掉浅色板。

### 7.3 WebEngine 的内存占用

独立 Chromium 进程，常驻约 150-200 MB。在 8 GB 显存的机器上，这部分是
**系统内存**不是显存，所以不直接冲突。但启动慢（首帧约 1.5 秒）。

**取舍**：换成 `QTextBrowser` 能省 150 MB 和 1 秒启动，但失去 Markdown
渲染质量。当前选择保留 WebEngine。

### 7.4 图标是运行时画的

`icons.py` 用 QPainter 画图标，不是资源文件。

**好处**：不依赖外部资源，DPI 自适应。
**坏处**：每个图标都是手写坐标，改设计要改代码。

---

## 八、调试工具

这几个文件不是产品代码，但开发时有用：

| 文件 | 用途 |
|---|---|
| `diag.py` | 打印窗口状态：DPI、exstyle、backdrop 生效情况 |
| `smoke.py` | 快速启动检查（不加载模型） |
| `shot.py` | 截图当前窗口到文件 |
| `test_responsive.py` | 测不同窗口宽度下的布局 |

`smoke.py` 尤其有用：不依赖模型服务就能验证「窗口能不能正常起来」。

---

## 九、想请教的问题

### Q-1 · 2020 行的主窗口该怎么拆

现在 57 个方法在一个类里。拆成 `WindowChrome` / `IdleManager` /
`SidebarController` / `TaskController` 是否合理？还是有别的切分方式？

我担心的是：拆完之后信号连接变成跨对象，可能更难调试。有没有衡量「拆得值
不值」的标准？

### Q-2 · 流式渲染要不要换方案

现在是「WebEngine + JS 注入 + 每帧合批」。三个 defer 层次的注释都在解释
为什么不能同步做。

有没有更简单的方案？比如：

- 用 `QTextBrowser` 只做纯文本流式，回答完再整体渲染成 HTML？
- 或者用 `QWebEngineView` 的 `runJavaScript` 换成 Qt 的 WebChannel？

### Q-3 · 主题切换该补完还是删掉

`set_mode("light")` 现在能调用但结果不一致。补完要改 `GlassBackdrop`、
`markdown.py`、所有控件重绘。删掉是删 100 行色板定义。

我倾向删掉——只有深色在用，浅色没人会切。但如果将来要支持，现在删了又得
加回来。

### Q-4 · Windows 窗口外观还有没有别的路

当前结论是「深色标题栏 + 自绘磨砂背景」，放弃了系统材质和真半透明。

有没有我没试过的组合？比如：

- `FramelessWindowHint` + 自绘标题栏 + 独立阴影窗口
- `DirectComposition` 自己做合成
- 升级到 Windows 11 的某些新 API

无边框方案我评估过：标题栏拖动、缩放、最大化全要自己实现，工作量大一个
数量级。但如果它能同时解决「深色标题栏 + 半透明 + 可截图」，可能是值得的。

### Q-5 · 三个 worker 是不是太多

`TaskWorker` / `BgWorker` / `_snap_worker` 并存，靠一把全局锁协调记忆访问。

能不能合并成一个 worker 队列？还是说分离是对的，只是锁的粒度需要细?

### Q-6 · 我漏掉了什么

这份文档只写了我知道自己在做什么的部分。UI 侧有没有明显的、我没意识到的
问题？

比如：DPI 缩放的边界情况、多显示器、高对比度模式、键盘导航……

---

## 十、如果只能回答一件事

**Q-1**。

2020 行 / 57 方法的主窗口是当前最大的维护负担，而且它还在增长。每次加功能
都在这个文件里加，边界越来越模糊。

其他问题（流式方案、主题切换、窗口外观）都有可行的现状或明确的取舍，而
主窗口的膨胀是持续恶化的。

---

## 附：怎么跑起来

```powershell
# 只验证窗口能起（不加载模型）
python src\ui\smoke.py

# 正常启动
python src\core\model_manager.py switch bonsai
python src\ui\run-ui.py

# 打印窗口状态
python src\ui\diag.py
```
