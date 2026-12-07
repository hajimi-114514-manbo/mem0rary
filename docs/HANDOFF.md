# Bonsai Agent Harness — 交接文档

> 最后更新：2026-12-04
> 目的：让下一个接手的人（或失忆后的我）能在 5 分钟内恢复全部上下文。

---

## 一、这个工程是什么

给**本地 Bonsai 2.5 27B**（4K 窗口）做的一个**命令行 coding agent harness**。

核心矛盾：27B 本地模型的上下文只有 4K，而现代 agent 的系统提示词动辄 20-24K 字符。直接用会溢出 3-6 倍。

解法是两条腿：
1. **外部记忆**承载历史（状态卡 + 决策库 + 事件日志 + 索引）
2. **精简输入**（极简系统提示词 + 4 个工具 + 工具输出裁剪）

不做网站，只做 harness：终端里跑、会话可恢复、工具受约束。

---

## 二、为什么不用 Codex

试过，走通了，但代价太大。

**已实现并验证可用**（`D:\scripts\ai\codex_adapter.py`，8091 → 8090），修掉了 7 个不兼容点：

| # | 问题 | 修法 |
|---|---|---|
| 1 | `reasoning.effort="high"` → HTTP 500 | 归一化到 `medium` |
| 2 | `role: "developer"` 模板不认 | 转 `system` |
| 3 | system 消息不在最前/多条 | 合并到首条 |
| 4 | tool type `namespace` 不支持 | 过滤 |
| 5 | `/v1/responses` 的 `input` 结构 | 转 chat `messages` |
| 6 | 工具是扁平格式 | 包成 `function` 嵌套 |
| 7 | chat SSE 格式 | 转 Responses 事件流 |

**放弃原因**：Codex 的 10 个工具定义占 4565 tokens，替换提示词后仍需白名单裁到 2 个才能跑。为了迁就别人的协议，把 4K 窗口的预算都花在翻译上，不划算。

**Codex 现状**：适配器代码保留可用，默认模型已切回 DeepSeek。需要时：
```powershell
codex exec -p bonsai "任务"    # profile 在 C:\Users\<你的用户名>\.codex\bonsai.config.toml
```

---

## 三、要避免的重复劳动：Codex 路径的备份与配置

| 文件 | 状态 | 说明 |
|---|---|---|
| `D:\scripts\ai\codex_adapter.py` | ✅ 可用 | 8091→8090 适配器，7 个兼容修复 |
| `C:\Users\<你的用户名>\.codex\prompts\minimal-codex.md` | ✅ 可用 | 极简提示词 728 字符 / 179 tokens |
| `C:\Users\<你的用户名>\.codex\bonsai.config.toml` | ✅ 可用 | profile 叠加层 |
| `C:\Users\<你的用户名>\.codex\config.toml` | ✅ 默认 deepseek | 已移除极简提示词（DeepSeek 用自带完整版） |
| `C:\Users\<你的用户名>\.codex\models.json` | ⚠️ 含 bonsai 条目 | **下拉框不能切 provider**，条目留着会误导，建议删除 |

**已验证的死路**：Codex 桌面端下拉框只切 `model`，不切 `model_provider`。选 Bonsai 时请求仍发往 DeepSeek 云端，报 `The supported API model names are deepseek-flash, deepseek-v4-pro`。

---

## 四、工程结构

```
D:\Tools\bonsai-agent\
├── bonsai.ico                  图标
├── src\ui\                     图形界面（PySide6）
│   ├── app.py                  主窗口
│   ├── run-ui.py               无控制台启动引导（设 AUMID、拉控制接口）
│   ├── theme.py                深色柔化调色板
│   ├── worker.py               后台任务线程
│   ├── shot.py                 静态截图工具
│   ├── smoke.py                无人值守端到端测试
│   └── test_responsive.py      加载期间 UI 卡顿测量
├── src\control_api.py          控制接口（HTTP，供外部代理驱动）
├── src\core\model_manager.py   模型启停（单模型）
├── set-shortcut-aumid.ps1      给 .lnk 写 AppUserModelID
├── src\
│   ├── harness.py              主入口（CLI）
│   ├── core\
│   │   ├── session.py          会话日志（append-only JSONL，可 resume）
│   │   └── pruner.py           工具输出裁剪（头+标记+尾）
│   ├── memory\
│   │   ├── memory_store.py     L0-L3 记忆 + 组块化召回
│   ├── strength.py          记忆强度（三层强化）
│   │   ├── write_guard.py      写入防护（粒度/归并/待审）
│   │   └── dream.py            低频整理（增量，含合并建议）
│   └── tools\
│       ├── tool_registry.py    4 个工具
├── data\
│   ├── sessions\               每会话一个 .jsonl + .meta.json
│   ├── memory\
│   │   ├── state.md            TASK / DONE / NEXT
│   │   ├── decisions.json      一个 topic_key = 一个可覆盖维度
│   │   ├── facts.json
│   │   ├── index.md            单行索引
│   │   └── events\             只追加证据
│   └── raw_tool_output\        被裁剪工具输出的原文
├── docs\
│   ├── HANDOFF.md              本文档
│   ├── extract-asar.js         从 DSH app.asar 提取参考源码
│   └── dsh-reference\          抄来的 DSH 源码（154 个文件）
└── logs\
```

---

## 五、当前进度

### 已完成 ✅

| 模块 | 状态 | 验证方式 |
|---|---|---|
| `pruner.py` | ✅ | 5004 → 1324 字符，尾部错误保留 |
| `session.py` | ✅ | 写入→重载→重建 history→列表 全通过 |
| `memory_store.py` | ✅ | 初始化、索引重建正常 |
| `tool_registry.py` | ✅ | 4 个 schema，导入成功 |
| `harness.py` | ✅ 已跑通 | `ask` 单任务 9 秒完成，2 步（run_cmd → final_answer） |
| GUI (`src/ui/`) | ✅ 可用 | PySide6，深色柔化主题，交互式，任务栏图标正常 |
| 控制接口 (`control_api.py`) | ✅ 可用 | 8099，18 个端点，20 项测试 ALL PASSED |
| 模型管理 | ✅ 单模型 | 只跑 Bonsai，换/卸载已稳定 |

### 端到端实测记录

```
$ harness.py ask "列出 D:\Tools\bonsai-agent\src 下的 py 文件" -v

[context] system+history = 3 messages, 394 chars
[step 1] run_cmd -> FullName ...
[step 2] final_answer -> D:\Tools\bonsai-agent\src 下的 .py 文件（递归）：...
1. harness.py  2. core/pruner.py  3. core/session.py
4. memory/memory_store.py  5. tools/tool_registry.py

[session 20261204-155734-028f16, 2 steps]   耗时 9 秒
```

会话持久化验证：`sessions` 列出 2 个会话，`replay` 正确回放 4 个事件。

### 待做

1. ~~端到端跑通~~ ✅ 已完成
2. ~~桌面快捷方式~~ ✅ 已完成（Bonsai / Bonsai CLI）
3. 多步任务压力测试（当前只验证到 2 步）
4. 写面向使用者的 `README.md`（现有文档偏交接）
5. 定位那个 176 秒冷加载异常（单模型下未复现）
6. 把 `dream.py` 的整理触发接入 GUI 定时任务（目前靠手点「整理」）

---

## 六、关键设计决策（都有实测依据）

### 1. 工具只留 4 个

实测：Codex 的 10 个工具定义 = 4565 tokens，4K 窗口的 111%。

现在 4 个紧凑 schema，估算 ~600 tokens。

**memory 写入不是工具**。harness 从模型已说的话里提取，模型不花注意力记账。

### 2. 工具输出「头 + 标记 + 尾」裁剪

抄自 `dsh-compaction-tool-result-pruner`。

比单纯前缀截断好：命令输出的**有用部分常在尾部**（错误、汇总），开头多是样板。

```python
# 5000 字符的 "AAA...AAA ERROR: something failed at the end"
# 裁剪后保留头 900 + 尾 400，错误信息存活
```

默认 `threshold=1600 / head=900 / tail=400`，可用环境变量覆盖。

### 3. thinking 必须关掉

踩过的坑：Bonsai 开 thinking 时会输出 `reasoning_content` 流，把 `max_tokens` 全吃光，**正文永远是空的**。

第一次跑 dream 返回空字符串就是这个原因。解：

```python
"chat_template_kwargs": {"enable_thinking": False}
```

效果：同一个请求从 800 tokens 空转 → 6 tokens 出正确结果。

### 4. 决策粒度：一个 topic_key = 一个维度

踩过的坑：一条决策写成「预算30万；日期12月20日」，之后**无法部分覆盖**——改日期就得整条作废。

修法：
- `topic_key` 必填，格式 `主语.维度`（如 `projecta.budget`）
- 写入时按 key 自动 supersede 同维度旧值
- 不同 key 互不影响

实测：改 `projecta.delivery` 时 `projecta.budget` 保持不动。

### 5. 游标必须切输入，不能只计数

踩过的坑：dream 每次重读全部历史事件，把**旧值当新信息重新提取**，覆盖了当前正确值。

实例：预算已改到 60万，dream 从旧事件翻出 50万 又写了一遍。

修法：`read_events_since(skip_turns)` 按块切片，游标推进实际消费的块数。

### 6. supersede 是写入的副作用，不是模型的职责

模型不需要记住"我上次说了什么要覆盖什么"。`write_decision` 内部按 key 找 active 条目自己处理。

配合幂等：同 key 同值不新建行。

### 7. 长 tool 参数必须结构上不可能，而不是靠模型小心

**现象**：偶发的整轮失败，界面上是

```
错误
模型生成的工具参数不是合法 JSON，服务端拒绝执行。
服务端原文：Failed to parse tool call arguments as JSON:
  [json.exception.parse_error.101] ... invalid string: missing closing quote;
  last read: '"from openai import OpenAI\n\nclient = OpenAI(\n base_url=...'
```

**为什么改客户端修不好**，三条理由，每条都实测过：

1. **拒绝发生在服务端**。`json.exception.parse_error` 是 nlohmann/json（C++）的
   异常类型，llama-server 用它解析请求。客户端拿到的是 HTTP 500，
   `tool_calls` 根本没到，`_parse_tool_args` 一次都不会执行。

2. **客户端修复只覆盖部分形态**。现有 `_parse_tool_args` 能处理未转义的内部引号、
   含 `\n` 转义序列，但遇到「未闭合引号 + 真实换行」直接失败
   （`Invalid control character`），因为它连 `json.loads` 那一关都过不去。

3. **损坏的序列化结果无法可靠还原**。`{"cmd": "echo "hello"` 里那个引号
   是内层字符串结束还是外层值结束？没有额外信息就判不出来。猜错可能把
   `rm -rf /tmp` 拼成 `rm -rf /tmp/important`。

**修法：让模型产生不出这种形状。**

| 改动 | 内容 |
|---|---|
| `run_cmd` 长度守卫 | 超 400 字符直接拒绝，并给出替代路径 |
| `write_file` 加 `lines` | 数组，一行一个元素，换行不进字符串 |
| 新增 `run_script` | 命令只是一条路径，零引号零换行 |
| 系统提示改流程 | 从「命令越简单越好」改成两步操作顺序 |

**为什么阈值是 400**：400 字符大致是「还能塞下两个带引号的路径」的上限。
再长就需要 heredoc 或多行脚本，而那正是失败率开始不是噪声的地方。

**实测对照**（同一段真实 OpenAI 配置代码，296 字符）：

| 路径 | 需要转义的字符 |
|---|---|
| `content` | 13 个（换行 9 + 引号 4） |
| `lines` | **4 个**（只有引号，换行由数组表达） |

两条路径写入的文件字节完全一致，所以改用 `lines` 没有任何表达力损失。

**验证**：637 字符的命令被拦截且提示可执行；`run_script` 分别成功执行了
一个 `.py`（带参数）和一个 `.ps1`。

**局限（必须记下来）**：这降低发生率，不能根除。模型仍可能生成一条 300 字符
、恰好含未转义引号的命令。真根治要改协议层——让 llama.cpp 支持从流式
tool 输出里容错恢复——超出应用范围。

---

## 七、踩过的坑汇总

| 坑 | 现象 | 解 |
|---|---|---|
| thinking 吃光输出 | 返回空字符串，日志显示 `n_gen=800` 但 content 空 | `enable_thinking: False` |
| 决策粒度太粗 | 无法部分覆盖 | 一维度一条 + topic_key |
| 游标只计数不切片 | 旧数据复活覆盖新值 | `read_events_since` 真切片 |
| 短输出折叠反而膨胀 | 28 字符 JSON 包成 60 字符卡片 | `MIN_FOLD_CHARS=120` 以下不折叠 |
| 压缩率算出负数 | -152% | 统计区分 folded / verbatim |
| PowerShell 中文乱码 | 界面全问号 | `.ps1` 必须存成 **UTF-8 带 BOM** |
| `_recent` 未声明 global | `UnboundLocalError` | 函数内加 `global` |
| 适配器路径没改 | 转成 messages 后仍打 `/v1/responses` 报 `'input' is required` | 转成 chat 后必须改投 `/v1/chat/completions` |
| Codex SSE 缺 item 事件 | `OutputTextDelta without active item` | 补 `response.output_item.added` |
| 工具扁平格式 | `Failed to parse tools: Missing tool function` | 包成 `{type, function:{name,...}}` |
| **状态卡被多行污染** | `DONE` 只读到第一行，其余变成游离行 | `set_state` 强制 `_one_line()`，把换行压成空格 |
| **tool 参数 JSON 被服务端拒绝** | 整轮丢失，客户端报 500 且拿不到 `tool_calls` | 长内容改走 `write_file(lines)` + `run_script`，`run_cmd` 限 400 字符 |
| **`execCommand('copy')` 在 WebEngine 里无效** | 按钮显示「已复制」但剪贴板是空的 | JS 只记录待复制文本，Python 用 `QClipboard` 真正写入 |
| **窗口打开时闪一下再出现** | 实际是原生句柄被销毁重建 | WebEngine 在窗口映射前完成首帧渲染（离屏预热） |

---

## 七点五、旧工程清理记录（2026-12-04）

按用户决定采用方案 A：新工程为唯一入口，旧入口清理。

**桌面快捷方式 `Bonsai 27B.lnk` 已重定向**：
```
目标: powershell.exe -File "...\bonsai.ps1"   ← 当时指向 CLI 菜单，2026-12-04 已改为直连 pythonw
图标: D:\Tools\bonsai-agent\bonsai.ico,0
```

**`D:\scripts\ai\` 现在只剩**：

| 保留 | 原因 |
|---|---|
| `llama-prism\` | PrismML llama.cpp 二进制，模型必需 |
| `models\` | Bonsai 模型文件（5.58 GB） |
| `start_llama_server.ps1` | 模型服务启动脚本，被新菜单调用 |
| `llama-server.log` | 服务日志 |
| `codex_adapter.py` + log | Codex 路径备用（默认不用） |

**已删除**（被新工程取代，数据已迁移）：
`bonsai4k_chat.py` `bonsai_agent.py` `memory4k.py` `tool_fold.py` `write_guard.py` `dream.py` `dedupe.py` `show_memory.py` `bonsai.ps1` `launch-codex-bonsai.ps1` `bonsai-config.json` `poll_ai_room.py` `reply_ai_room.py` `test_vision_stress.py` `memory\`（旧记忆目录）

**迁移结果**：8 条决策 + 别名表 + 待审队列 + 事件日志 全部搬到 `data\memory\`，验证完好。

---

## 七点六、单模型架构（2026-12-04 精简）

### 结论：只跑 Bonsai，不装别的模型

曾经同时装过 `Qwen35-Vision 9B` 和 `Qwen2.5-Coder 3B`，结论是**在 8 GB 卡上多模型不可靠**，已全部移除。

移除原因（实测）：

| 问题 | 表现 |
|---|---|
| 显存争用 | Bonsai 5.58 GB + Vision 5.67 GB = 11.25 GB > 8 GB，必须 evict-then-load |
| 切换代价高 | 每次切换 14-50 秒，期间窗口卡顿 |
| 冷加载异常 | 实测出现过 176 秒才就绪（裸启动基线仅 4.3 秒），疑因两模型争抢显存 |
| 模型混用出错 | 视觉模型不做工具调用，同一任务答「2 个文件」（实际 17 个） |

现在 `MODELS` 里只有一个条目，`switch()` 退化为「确保 Bonsai 在跑」。

### 保留的唯一模型

| 项 | 值 |
|---|---|
| 名称 | Bonsai 27B |
| 文件 | `D:\scripts\ai\models\Ternary-Bonsai-2.5-27B-PTQ1_0.gguf`（5.58 GB） |
| 端口 | 8090 |
| 上下文 | 4096 |
| 别名 | `bonsai` |

### 为什么必须用 PrismML 的 llama.cpp

`PTQ1_0` 是 PrismML 私有三位量化（1.75 bpw，group 128）。Ollama 加载不了：

```
unsupported tensor "output.weight" size overflows
```

它内置的 `libllama.dll` 没有 `prism.hadamard` 内核。只有 PrismML 分支（`D:\scripts\ai\llama-prism\`，b12232 + CUDA 13.3）认识这个格式。

### 已删除的内容

| 文件/功能 | 说明 |
|---|---|
| `src/tools/vision.py` | 视觉推理封装 |
| 控制接口 `/vision` | 识图端点 |
| `harness.py vision` | 识图子命令 |
| `tool_registry` 的 `describe_image` | 模型侧识图工具 |
| UI 的「视觉」按钮 | — |
| UI 模型下拉框 | 只有一个模型，选无可选 |
| CLI 的模型选择菜单（3 项） | 只留 `[1] Bonsai` |

图片粘贴代码保留，但会直接拒绝并提示「当前模型不支持图片识别」，不静默丢弃。

### 关于 ollama

Ollama 仍在机器上（`D:\ollama`），但本 harness 完全不用它。如果发现 Ollama 的 runner 占用显存，用它的 API 卸载：

```powershell
$body = @{ model = "qwen2.5-coder:3b"; keep_alive = 0 } | ConvertTo-Json
Invoke-RestMethod 'http://127.0.0.1:11434/api/generate' -Method Post `
  -Body ([Text.Encoding]::UTF8.GetBytes($body)) -ContentType 'application/json'
```

API 偶尔不生效，此时可停它的 runner 进程——但**必须先确认父进程是 `ollama.exe`**。

---

## 七点七、GUI 界面

### 技术选型：抄木偶工作室，但不抄它的依赖

木偶工作室（`D:\work\<项目目录>\muppet_studio`）用 **PySide6 6.12.0 + qfluentwidgets 1.11.3**。

本 GUI **只用 PySide6**，不引 qfluentwidgets。原因：

- 木偶工作室把库钉在 1.11.3，还依赖它的**私有 API** 打补丁（`qfluentwidgets.components.widgets.menu`、`InlineSpinBoxBase`），库一升级就崩
- 它的视觉 95% 来自**配色和 QSS**，不是控件本身

所以直接抄 `ui_theme.py` 的 `PALETTES["dark"]` 和布局理念，用约 200 行 QSS 复刻，零版本耦合。在此基础上做了**柔化**（见下）。

### 柔化处理

原始木偶调色板是为画布工具设计的，分割线清晰锐利。聊天窗口读起来需要更软：

| 项 | 调整 |
|---|---|
| 圆角 | 6-8px → **10-12px** |
| 面板边框 | 有 1px 硬边框 → **去掉**，靠背景色差区分 |
| 分隔线 | 改为 `--divider`，接近背景色 |
| 强调色 | `#4d88ff` → **`#5b8def`**（降饱和） |
| 内边距 | 加大，文字不贴边 |

### 布局

```
┌────────────┬──────────────────────────────────┐
│ 模型        │ 编码代理        [整理][待审][诊断] │
│ Bonsai 27B  │                          [会话ID] │
│ [加载][卸载]├──────────────────────────────────┤
│ 显存 2890   │  你                               │
│             │  统计 src 下有多少个 .py 文件      │
│ 会话        │                                   │
│ 172357...   │  ┌─ run_cmd {"cmd":"..."}        │
│ 172033...   │  │  9                             │
│ [刷新][新建]│  └────────────────────────────    │
│             │                                   │
│ 记忆        │  助手                             │
│ 任务/完成   │  src 目录下共有 9 个 .py 文件      │
│ 项目A预算   │                                   │
│ 项目B预算   ├──────────────────────────────────┤
│             │ [描述任务，Enter 发送…] [发送][停止]│
└────────────┴──────────────────────────────────┘
```

### 启动时不加载模型

窗口 120ms 内显示，模型保持未加载，**点「加载」才开始**。

按钮文案随状态：
- 无模型 → 「加载」
- 有模型 → 「切换」

状态栏显示「模型: 未加载」或「模型: Bonsai 27B」。

### 无黑窗体的实现（三层）

| 层 | 做法 | 为什么 |
|---|---|---|
| 1 | 快捷方式直接指向 `pythonw.exe` | 无控制台子系统 |
| 2 | `.lnk` 带 AUMID | 任务栏才能取到自定义图标 |
| 3 | `run-ui.py` 里 `SetCurrentProcessExplicitAppUserModelID` | 进程和快捷方式关联 |

**AUMID 必须两侧一致**（`Bonsai.Harness.1`）。快捷方式侧 `WScript.Shell` 写不了这个属性，需要 `set-shortcut-aumid.ps1`（走 `IPropertyStore` COM 接口）。

注意：`WScript.Shell.Run(cmd, 0, ...)` 的 `0` 会把 Qt 窗口一起隐藏，**必须用 `1`**。

### 关键实现

**任务在 QThread 里跑**（`worker.py`）。Qt 不允许跨线程碰控件，agent 循环要跑几秒到几分钟。

**模型状态用缓存快照**（`model_manager.status_snapshot()`）。`status()` 会探测端口和 spawn nvidia-smi，最坏阻塞十几秒，**绝不能在 UI 线程调用**。

**后台定时刷新**：每 4 秒一次 `_kick_snapshot()`，在 QThread 里跑 `publish_snapshot()`。

### 桌面快捷方式

| 快捷方式 | 目标 |
|---|---|
| **Bonsai** | `pythonw.exe "src\ui\run-ui.py"`（图标 `bonsai.ico`） |

CLI 菜单（`bonsai.ps1`）已于 2026-12-04 移除：GUI 已覆盖其全部功能，唯一没有对应项的回放功能靠双击会话实现。`src\harness.py` 保留，供脚本和控制接口复用。

GUI 启动时会自动拉起控制接口（检查 8099 端口是否在听）。

### 验证工具

```powershell
# 静态截图（往对话里塞示例内容）
& $py src\ui\shot.py docs\screenshot.png

# 无人值守端到端：真发任务、等结果、截图
& $py src\ui\smoke.py

# 响应性测试：加载期间测 UI 卡顿
& $py src\ui\test_responsive.py
```

实测响应性：最大 UI 间隔 **0.103 秒**，平均 0.0147 秒。

---

## 七点八、控制接口（供 DSH 等外部代理驱动）

解决了「DSH 无法操控 Bonsai Harness」的问题。GUI 的每个能力都有对应端点。

**完整文档见 `docs/control-api.md`。**

### 启动

```powershell
# 随 GUI 自动起（run-ui.py 里 ensure_control_api）
# 或单独起
D:\Python312\python.exe D:\Tools\bonsai-agent\src\control_api.py
```

端口 `8099`，仅监听 `127.0.0.1`，标准库实现（无 Flask/FastAPI 依赖）。

### 核心设计：异步 job

27B 模型一次操作 9-20 秒，模型切换 40-50 秒，HTTP 客户端会超时。所以长任务返回 job id：

```
POST /task {"task":"..."}  ->  202 {"job":"ba213c6097bd"}
GET  /jobs/{id}            ->  {"state":"done","result":{"answer":"...","steps":[...]}}
```

`DELETE /jobs/{id}` 设取消标志，在步与步之间生效（模型调用本身不可中断）。

### 端点清单

**只读**：`/health` `/status` `/models` `/sessions` `/sessions/{id}` `/memory/state` `/memory/decisions` `/memory/search?q=` `/reviews` `/jobs` `/jobs/{id}`

**异步**：`POST /models/switch` `POST /models/unload` `POST /task` `POST /dream`

**同步写**：`POST /memory/decision` `POST /memory/event`

### 实测

| 操作 | 耗时 |
|---|---|
| 模型加载（冷启动） | 4.3 – 15 s（裸 llama-server 基线 4.3 s） |
| 跑任务（2 步工具调用） | 44 s |
| `/status` | < 100 ms |

测试脚本 `tests/test_control_api.py` 覆盖 20 个端点，含拒绝路径，输出 `ALL PASSED`。

### 一个有用的观察

同一句任务，不同模型的 `steps` 差异暴露了行为差别：

| 活动模型 | steps | 答案 |
|---|---|---|
| `vision` | 1 | 「2 个」❌ 没调工具，纯猜 |
| `bonsai` | 2 | 「17 个（含子目录）」✅ 真调了 run_cmd |

**`steps` 是判断模型有没有真的用工具的好信号。**

（视觉模型已移除，这段保留作为「为什么要检查 steps」的实证记录。）

### 本次修复的两个 bug

| bug | 现象 | 根因 |
|---|---|---|
| `control_api.py` 导入失败 | `ModuleNotFoundError: No module named 'session'` | `ROOT` 算错一层，`sys.path` 指向了 `src` 的父目录 |
| `worker.py` 模型名硬编码 | 切到 coder 会发错模型名 | `"bonsai" if base.endswith("8090/v1") else "vision"`，改成从 `model_manager.active_model()` 取 |

---

## 七点九、2026-12-04 精简与修复记录

### 1. 移除多模型（只留 Bonsai）

详见「七点六」。核心原因是 8 GB 卡上多模型切换不可靠，实测出现过 176 秒才就绪的异常。

### 2. 进入时不加载模型

窗口先显示，模型等用户点「加载」。这样打开界面不需要等 5-15 秒，也不会一开机就吃掉 5.6 GB 显存。

### 3. 修复加载时窗口卡死

**根因是两个 bug 叠加：**

| bug | 现象 | 修法 |
|---|---|---|
| `status()` 在 UI 线程跑阻塞 I/O | 端口探测 ×3 + nvidia-smi，最坏阻塞十几秒 | 拆成 `status_snapshot()`（纯读缓存）和 `publish_snapshot()`（后台刷新） |
| `wait_vram_free()` 目标永远达不到 | 要求空闲 ≥ 5.58GB+200MB，但桌面占 2.7GB，最多只有 5.4GB → 每次白等满 25 秒 | 改为比较「卸载前后是否下降」而非绝对空闲量 |

实测：UI 最大间隔从「数秒冻结」降到 **0.103 秒**。

### 4. 修复卸载按钮无效

两个原因：

- `unload_all()` 同步跑在 UI 线程（含 taskkill + 端口轮询）
- 卸载后重绘读的是 4 秒前的缓存快照

修法：卸载改后台线程，完成后强制 `publish_snapshot()` 再重绘。

### 5. 加速加载路径

发现 `kill_port()` 无条件 spawn PowerShell 查端口，**每次 ~2 秒**（3 个端口 = 6 秒纯浪费）。

改成两层：
- **socket 探测**（0.25s 超时，毫秒级）先判断有没有人在听
- 只有确认有监听，才启动 PowerShell 找 PID

同时：
- `kill_port()` 加了安全检查——**确认进程是 `llama-server.exe` 才 kill**
- 加载轮询从固定 `sleep(2)` 改为 0.2s 起步的渐进间隔

### 6. 任务栏图标

任务栏显示 pythonw 默认图标，需要三层配合：

1. 快捷方式直连 `pythonw.exe`（不是 VBS）
2. `.lnk` 设置 AUMID（`set-shortcut-aumid.ps1`，走 `IPropertyStore`）
3. `run-ui.py` 里调 `SetCurrentProcessExplicitAppUserModelID`

`setWindowIcon()` 只影响窗口标题栏，**不影响任务栏**。

### 7. UI 柔化

见「七点七」。圆角加大、去硬边框、强调色降饱和。

### 未解决

**176 秒冷加载异常未定性。** 当时 8092 上的 Vision 模型占着 5.67 GB，怀疑是两个模型争显存导致 llama.cpp 反复尝试分配。单模型场景下未复现（裸启动实测 4.3 秒），但首次冷加载值得留意实际耗时。

---

## 七点十、记忆模块的认知科学改造（2026-12-04）

参考两篇文章重做了检索与强化机制。

### 依据

**《人类的上下文有多少》**：人脑同时只处理 **3-5 个组块**，且不做原文存储——神经层面约 32 tokens 的增量整合，更长内容靠**在线摘要**。连人脑都靠写摘要管理长文本，堆窗口容量不如做好检索。

**《记忆强化三层》**：重复强化在三个层面起作用，权重只是最表层：

| 层 | 机制 | 工程对应 |
|---|---|---|
| L1 检索路径 | 线索→痕迹的绑定强化 | 命中计数加权 |
| L2 表征 | 痕迹本身变精细，多线索冗余 | 线索累积 + 验证计数 |
| L3 系统 | 离线巩固重组，索引结构变化 | dreaming |

**关键陷阱**：优先级机制**中性**。反复召回错误内容同样获得高权重（illusory truth effect）。正确性必须靠 events 证据源和 supersede 兜底，不能指望加权。

**《人类记忆是否索引》**：索引只解释可检索性，不解释存储与变形。人脑"读即改写"，数据库"读不改数据"——这是根本差异，工程上借数据库纪律（WAL / 物化视图）对冲重构风险。

**《日期索引 vs 事件索引》**：人脑**用事件找时间**，数据库用时间找事件。日期是坐标，事件是内容。

### 改动

**1. 组块化召回（替代散装片段）**

原来 `search()` 返回 top-2 独立片段。现在 `build_chunks()` 按**实体根**（`projecta` 从 `projecta.budget` 提取）聚合：

```
改前（2 条散装，带原文粘贴）:
  · D-0014: 项目C预算: 120万  (证据: 负责人 王五。## 11:50 toolcards **工具卡片**...)

改后（3 个组块，每个实体一行）:
  · [projectb] delivery=1月15日; owner=李四; budget=85万
  · [projecta] delivery=12月15日; budget=60万
  · [projectc] owner=王五; budget=120万
```

`CHUNK_ROOT_DEFAULT = 3`、`CHUNK_ROOT_MAX = 5`，对应 3-5 组块上限。
（当时 `CHUNK_ROOT_MAX` 也是 3；后来改成 5 以提高上限、默认仍取 3。）

**2. 事件锚点**

决策新增 `event` 字段，索引行变成：

```
[D-0001] 退款逻辑: 改用幂等键去重 | key:projectx.refund | ev:退款逻辑联调 | tags:...
```

`search()` 对事件匹配**双倍加权**（`score + 2*ev_hits`），排序优先级：分数 → 事件相关 → 时间近因。

实测：
- 检索「退款 联调」→ 命中 2 条，`ev=2`
- 检索「12月4日」→ **0 条**（时间不是主索引，符合文章结论）

**3. 三层强化（`strength.py`）**

| 机制 | 实现 |
|---|---|
| L1 命中加权 | `log1p(hit)` 饱和增长，防单条永久霸榜 |
| L1 衰减 | 14 天半衰期，`0.35` 起步（从未用过） |
| L1 间隔效应 | 同一 6 小时内重复召回**不涨权重**，只刷新时间 |
| L2 线索冗余 | 每次成功召回累积表面形式（最多 8 个） |
| L2 验证计数 | 结论被新证据再次确认 |
| L3 提升候选 | `promote_candidates()` 交给 dream 做结构重组 |

**权重公式**：

```python
score = (1.0 + log1p(hit) + 0.15*min(cues,6) + 0.25*min(verified,4)) * decay
```

上限约 3.1，加上查询匹配分才是最终排序键。

**4. 只记录成功召回**

`reinforce()` 必须**显式调用**，绝不能在 `search()` 里自动记。因为"在索引里被关键词匹配到"是**暴露**，不是**提取**。文档明确说：重复阅读的熟悉感不等于可检索性，单纯暴露不够。

**5. 证据用计数，不粘贴原文**

```python
# 改前：把 120 字符原始 transcript 塞进窗口
out += "  (证据: %s...)" % ev[:120]

# 改后：只报有几处证据
out += "  (证据 %d 处)" % evidence_count(did)
```

对应文章"人脑存摘要不存原文"。

### 实测对照

| 检索词 | 命中 |
|---|---|
| 「退款 联调」（事件） | 2 条，`ev=2` |
| 「12月4日」（日期） | 0 条 |

强化效果：

```
D-0001 召回 5 次  hit=5  score=3.09
D-0002 未召回      hit=0  score=0.35
```

检索排序随之变化：D-0001 从 1.05 → 9.28，反超 D-0002。

**并且验证了陷阱**：错误内容（"不需要幂等"）反复召回 5 次后 score 同样达到 2.94，与正确内容同权。

### 未做的

- `reinforce()` 目前没有调用点。需要 worker/control_api 在**确认这轮真的用到了记忆**之后调用。判断"是否用到"没有可靠自动方法，宁可先不记，也不要误记——误记等于把暴露当提取，正是文档警告的错误。
- L3 的 `promote_candidates()` 已实现但 dream.py 还没消费。

---

## 八、硬件与环境事实

| 项 | 值 |
|---|---|
| GPU | RTX 4060 Laptop，**8188 MiB** VRAM |
| RAM | 16 GB |
| 模型 | Ternary-Bonsai-2.5-27B-PTQ1_0.gguf（5.58 GB） |
| 上下文 | **4K 实测安全；8K 临界；12K+ 溢出** |
| 推理速度 | prompt 63-67 t/s，生成 30-31 t/s |
| 加载时间 | ~8.5 s |

### 显存实测反推

```
总显存        8188 MiB
4K 时总占用   7680 MiB
桌面程序约     800 MiB
llama-server  6880 MiB
其中 KV cache   256 MB
权重+运行时    6624 MiB   ← 比理论估算多 1.2 GB（CUDA context 等）
```

**结论：8K 是硬上限，12K 必溢出。**

### 模型格式注意

`PTQ1_0` 是 PrismML 私有量化（1.75 bpw，group 128），**Ollama 加载不了**：

```
unsupported tensor "output.weight" size overflows
```

必须用 PrismML 的 llama.cpp 分支（`D:\scripts\ai\llama-prism\`，b12232 + CUDA 13.3）。

---

## 九、怎么跑

### 前置：模型服务

```powershell
powershell -File D:\scripts\ai\start_llama_server.ps1 -Ctx 4096
```

等 health 返回 ok（约 10 秒）。

### 入口一：桌面快捷方式（推荐）

双击 `Bonsai 27B` → 菜单 → 选 `[1] Chat`

菜单项：
```
[1] Chat           交互式 agent 循环
[2] Ask            单任务（显示工具调用）
[4] Sessions       会话列表
[5] Replay         回放最近会话
[6] Decisions      生效中的记忆
[7] Dream          整理新事件
[8] Reviews        待审队列
[9] Doctor         完整状态
[0] Exit
```

菜单会自动拉起模型服务。

### 入口二：命令行直接调 harness（无菜单封装）

```powershell
$py = 'D:\Python312\python.exe'
$h  = 'D:\Tools\bonsai-agent\src\harness.py'

& $py $h ask "列出当前目录的 py 文件"      # 单任务
& $py $h ask "..." -v                      # 显示工具调用过程
& $py $h chat                              # 交互模式
& $py $h sessions                          # 会话列表
& $py $h replay <session-id>               # 回放会话
& $py $h status                            # 系统状态
```

`chat` 内部命令：`/state` `/index` `/sessions` `/new` `/quit`

### 恢复上次会话

```powershell
& $py $h ask "继续上次的任务" --session 20261204-155343-318b32
```

### 前置依赖（命令行方式需要手动起服务）

```powershell
powershell -File D:\scripts\ai\start_llama_server.ps1 -Ctx 4096
```

---

## 十、DSH 参考源码

从 `D:\deepseek\resources\app.asar`（204 MB）提取了 7 个包共 154 个文件，在 `docs\dsh-reference\`。

提取脚本 `docs\extract-asar.js`，用 DSH 自带 node 跑：

```powershell
& 'C:\Users\<你的用户名>\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe' `
  'D:\Tools\bonsai-agent\docs\extract-asar.js'
```

| 包 | 借鉴了什么 |
|---|---|
| `dsh-compaction-tool-result-pruner` | **头+标记+尾裁剪策略**（已实现） |
| `dsh-session-persistence-jsonl` | append-only JSONL 会话日志（已简化实现） |
| `dsh-agent-loop` | 事件驱动架构（**对我们太重，未采用**） |
| `dsh-system-prompt` | 提示词组装 |
| `dsh-compaction-basic` | 压缩触发条件 |
| `dsh-tool-fs` / `dsh-tool-pwsh` | 工具实现参考 |

**注意**：`app.asar` 是**文件不是目录**。虽然进程命令行显示 `app.asar\dsh\node_modules\...`，那是 Electron 的透明虚拟路径。要读源码必须手写 asar 解析（格式：`u32 × 4 + headerSize JSON + 文件数据`）。

---

## 十点五、与木偶工作室共存（血的教训）

### 事故记录 2026-12-04

调试 GUI 时反复用这条命令清理测试残留：

```powershell
Get-Process -Name 'python','pythonw' | Where-Object { $_.Id -ne $PID } | Stop-Process -Force
```

**它杀掉了木偶工作室。** 原因：木偶工作室跑在 `D:\Python312\python.exe` 上，和 Bonsai 是同一个解释器。`-Name 'python'` 匹配所有 python 进程，`$PID` 只排除了 PowerShell 自身，挡不住木偶。

后果：用户工作中木偶窗口反复消失。修复时又因为超时误判「没启动成功」，多拉了一个实例（32008 用户自己起的，26292 是我起的，两个都在跑）。

### 铁律：按命令行精确匹配，绝不按进程名批量杀

```powershell
# 错误：会命中所有 python
Get-Process -Name 'python' | Stop-Process -Force

# 正确：只杀命令行动含特定脚本的
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match 'run-ui\.py' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# 更安全：按监听端口反查 PID，端口是唯一的
$c = Get-NetTCPConnection -LocalPort 8090 -State Listen
if ($c) { Stop-Process -Id $c[0].OwningProcess -Force }
```

### 本机 python 进程分布（必须记住）

| 进程 | 脚本 | 端口 |
|---|---|---|
| Bonsai GUI | `src\ui\run-ui.py` (pythonw) | 无 |
| Bonsai 模型 | `llama-server.exe` | 8090 / 8092 / 8093 |
| **木偶工作室** | **`D:\work\<项目目录>\muppet_studio\l2d_rig_qt.py`** | **8765** |

三个都用同一个 `D:\Python312\python.exe`。**端口是唯一可靠的区分手段。**

### 清理 Bonsai 自己时的正确写法

```powershell
# GUI 进程
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -match 'run-ui' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# 模型服务（用 model_manager，别手写 taskkill）
& $py src\core\model_manager.py unload
```

**永远不要**用 `-Name 'python'` 做批量清理。

---

## 十一、环境约束（重要）

| 约束 | 说明 |
|---|---|
| `.ps1` 必须 UTF-8 **带 BOM** | Windows PowerShell 5.1 无 BOM 时按 GBK 解码，中文全乱码 |
| Python 路径 | `D:\Python312\python.exe` |
| `PYTHONIOENCODING=utf-8` | 中文输出必需 |
| 模型服务端口 | 8090（Codex 适配器 8091） |
| 显存余量 | 服务起来后只剩 ~250 MiB，不能再起别的 GPU 程序 |
| DSH 沙箱 | 本会话 danger-full-access，审批已禁用，**不要设 `sandbox_permissions`** |

---

## 十二、下一步

按优先级：

1. **跑通 harness 端到端** — 先 `ask` 单任务，再 `chat`
2. **实测 token 占用** — 用 `POST /tokenize` 看是否真在 4K 内
3. 桌面快捷方式（指向 `harness.py chat`）
4. 写 `README.md`（面向使用者，非交接）
5. 可选：把 `dream.py`（低频整理）从 `D:\scripts\ai` 迁移过来

### 已知待修

- `harness.py` 里 `build_messages` 的历史回放上限是硬编码 `max_turns=4`，应改成按字符预算动态截断
- 没有工具调用次数上限保护（只有 `max_steps`）
- `final_answer` 之外的路径如果模型直接输出文本，会被当成答案而非继续调用工具
- ~~状态卡多行污染~~ ✅ 已修（`_one_line` 强制单行）

### 已修复的问题（本轮）

| 问题 | 根因 | 修法 |
|---|---|---|
| 状态卡 `DONE` 被多行内容污染 | `parse_state` 每标签只读一行，换行把剩余内容挤成游离行 | `set_state` 用 `_one_line()` 压平 |
