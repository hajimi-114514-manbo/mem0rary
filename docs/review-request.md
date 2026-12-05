# Bonsai Memory — 现状求教（含代码仓库）

> 2026-12-05
> 仓库：https://github.com/hajimi-114514-manbo/mem0rary
> 目的：请人评审当前实现，指出下一步该做什么、哪里想错了

---

## 一、这是什么

一个跑在 Windows + RTX 4060 Laptop（8 GB 显存）上的本地编码代理的记忆系统。

主模型是 **Bonsai 27B**（三元量化，权重占 5.58 GB），启动上下文 8192。
显存装不下更大的窗口，所以**应用层按 6K 规划**：多出来的 2K 是给分页留的
缓冲，不是可用的空间。

两条硬纪律：

```
输入 + 输出预留 ≤ 5900 token
输出预留       ≥ 2000 token
```

第二条是底线。8K 接近这张卡的极限，其他程序一占显存就会分页，而框架分页时
从**尾部**截断——尾部正是输出预留。用户看到的是「模型没说话」，比「模型知道
得少」糟得多。

---

## 二、代码仓库

```
https://github.com/hajimi-114514-manbo/mem0rary
```

**已推送**（MIT 无，私有内容未上传）：

| 目录 | 内容 |
|---|---|
| `src/memory/` | memory_store、strength、write_guard、dream、narrative、reader |
| `src/core/` | profiles（预算表）、model_manager、session、pruner |
| `src/ui/` | app、worker、chatview、markdown、glassbackdrop、wallpaper |
| `tests/` | eval_memory、test_memory_scope、test_global_memory |
| `docs/` | memory-architecture（46 KB，完整设计） |

**未推送**：`data/`（真实会话与记忆）、`logs/`、开发过程截图。
仓库是公开的，只放代码和文档。

---

## 三、当前架构

### 3.1 四层存储

| 层 | 职责 |
|---|---|
| L0 `state.md` | 当前任务状态，TASK / DONE / NEXT，强制单行 |
| L1 `decisions.json` / `facts.json` | 结构化结论，带 supersedes 版本链 |
| L2 `events/*.md` | 原始事件流，只追加，永不改写 |
| L3 `index.md` | 检索索引，可从 L1/L2 重建 |

L2 是证据锚点：L1 提炼错了，原文是唯一能重来的依据。

### 3.2 三种作用域（已做两种）

```
data/memory/
├── global/              ← 跨会话，已实现
│   ├── decisions.json  facts.json  index.md  state.md
│   └── events/
├── sessions/<id>/       ← 会话隔离，已实现
├── key_aliases.json     ← 工具知识（全局）
├── pressure.json        ← 机器状态（全局）
└── projects/<id>/       ← 未实现
```

**ID 前缀**：`G-` global、`P-` project、`D-` session。
但所有权由 `scope_id` 字段决定，前缀只是可读性提示。

### 3.3 两条正交的预算维度

**Tier**（机器压力）：`design` / `safe`，由实测 `prompt_tokens` 切换
（≥85% 窗口切入，回落到 70%×85% 才退出，因为分页是粘性的）。

**Profile**（任务类型）：`general` / `novel`。

|  | general 设计 | general 安全 | novel 设计 |
|---|---|---|---|
| 系统+工具 | 400 | 400 | 400 |
| 状态卡 | 500 | 500 | 500 |
| 原文块 | — | — | 2500 |
| 最近对话 | 1200 | 600 | 0 |
| 检索 | 1800 | 900 | 500 |
| 输出预留 | 2000 | 2000 | 2000 |
| **合计** | **5900** | **4400** | **5900** |

`novel` 砍掉最近对话（读长文是单向流），把空间给原文块。

### 3.4 检索：按实体根组块化

```python
chunk = {
    "root": "proja",
    "text": "[proja] 项目A预算(budget)=60万; 项目A交付(delivery)=12月15日",
    "scope": "session",
    "ids": ["D-0007", "D-0009"],
}
```

每组块 480 字符上限，单条值 80 字符。默认取 3 个，上限 5 个。

跨作用域检索 `build_scoped_chunks()`：读 Session → Global，按 root 合并，
**Session 有小的加权加成**（+2.0 vs +0.5）但不是乘数——明显更强的 Global
匹配仍能浮上来。

这个设计来自一条评审意见：

> Global 是长期默认值，不是不可覆盖的命令。
> Global「偏好简洁」vs Session「当前要写 5000 字文档」——应遵循当前任务。

---

## 四、已实现的关键机制

### 4.1 来源追踪（P1）

强度衡量「召回得多」，不衡量「是真的」。两者必须分开。

| 来源 | 权重 |
|---|---|
| `explicit_user` | 1.00 |
| `tool_read` | 0.95 |
| `multi_evidence` | 0.85 |
| `dream` | 0.65 |
| `inferred` | 0.40 |

权威阈值 `0.85`：低于它的来源在位置更晚时也不能单独覆盖已有记录。

每条决策携带：

```json
{
  "source_type": "explicit_user",
  "confidence": 1.0,
  "evidence": "events up to block 10",
  "verification_status": "unverified",
  "scope": "global",
  "scope_id": "global",
  "created_at": "2026-12-05T22:30:00"
}
```

### 4.2 dream 五态变更提案

旧规则是「提取值 ≠ active 就跳过」。它防住了旧事件重放，但对合法变更失聪——
预算从 60 万改成 80 万，80 万会被同样丢弃。

现在分五种：

| 状态 | 条件 | 动作 |
|---|---|---|
| `new` | 无 active 记录 | 写入 |
| `confirm` | 与现值相同 | 记确认，不新增行 |
| `update` | 事件流中位置更晚 **且** 来源够强 | 写入并 supersede |
| `conflict` | 无法定位 / 同位置两个值 / 来源太弱 | 进待审队列 |
| `ignore` | 位置更早 | 跳过（真正的重放） |

判断依据是**值出现在哪个事件序号**——这个信息已经在证据里，不需再问模型。

### 4.3 事件序号与双时间戳

```text
## 21:56 user #3
<!-- occurred_at=2026-12-05T21:56:58 recorded_at=2026-12-05T21:56:58 -->
预算调整到80万
```

- `#3`：会话内单调递增，跨进程持久化
- `occurred_at`：事情发生的时间，调用方可指定
- `recorded_at`：本进程写入的时间

分开是为了**迟到事件**：补录的旧事件 `recorded_at` 很新但 `occurred_at` 很旧，
排序必须用后者。

`event_meta()` 单次扫描兼容新旧两种头部格式（旧日志没有 `#seq`）。

### 4.4 MemoryStore 实例化

```python
store = m.get_store("global")
with store.activate():          # 上下文管理器，异常也释放
    m.write_decision(...)
```

替代了模块级路径重绑。模块函数保留为兼容层（60 多个调用点未改）。

### 4.5 会话锁

路径是模块级变量，多个 worker 并行时会互相覆盖。`_SESSION_LOCK`（RLock）
在整轮任务期间持有。

实测这个应用同时可有 **TaskWorker + 4 处 BgWorker + SnapWorker**。

---

## 五、评测基线

`tests/eval_memory.py`，不需要加载模型，CPU 秒级跑完。

```
召回率 Recall@K   1.00   (6/6)
MRR              0.722
过时值召回率      0.00
平均 token       42
变更分类正确率    6/6
```

**为什么不只看召回**：把一切都注入能拉满召回，precision 崩了，回答反而更差。
这三个指标要一起看。

测试集规模：**8 条用例**。这是当前最大的短板之一。

另外两套验收：

- `test_memory_scope.py` 9/9（实例隔离、嵌套恢复、异常释放锁、并发）
- `test_global_memory.py` 13/13（跨会话读取、会话隔离、Token 预算、并发写）

---

## 六、踩过的坑（都写进文档了）

列几条有代表性的，因为它们是真实花时间的地方：

**1. 浅色系统主题下所有系统磨砂材质失效**

`Mica`、`Acrylic`、`DWMWA_CAPTION_COLOR` 全部跟随系统明暗。写入返回 0 但
`DwmGetWindowAttribute` 读回 `E_INVALIDARG`——**写入成功 ≠ 生效**。

**2. `layered` 与深色标题栏互斥**

`exstyle 0x80100`（layered）必然让标题栏变浅色，`0x100` 才能深色。两者不
可兼得。

**3. `SetWinEventHook` 不声明 `argtypes` 就静默失效**

返回一个看起来正常的句柄，但回调永远不被调用。排查了很久。

**4. `_matched_rows` 硬编码 `D-` 前缀**

加了 Global 之后，所有 `[G-0001]` 对检索不可见——查它自己的 topic 返回 0 组块。
这个 bug 只有真正写入 Global 数据才会暴露。

**5. 评测抓到的第一个「bug」其实是我测试用例写错了**

`ignore-earlier` 返回 `update` 看着像 bug，实际是 fixture 里现值放早了，
`update` 才是正确行为。**看到评测失败要先确认预期是否正确。**

---

## 七、想请教的问题

### Q1 · 测试集怎么建才有意义

现在 8 条用例，覆盖：精确匹配、事件锚点、版本冲突、无关查询。

扩到 30-50 条该覆盖什么？我想到的是：同义表达、时间冲突、旧值重放、
相似项目名、跨作用域、长尾无关查询。

但**用例是怎么来的**？手工编造的场景和真实使用分布差很远。有没有更靠谱的
做法？

### Q2 · MRR 0.722 值得优化吗

召回是满的，排序不够好。当前打分：

```
event 锚点匹配 ×2
强度（hit_count + 14 天半衰期衰减）
来源可信度
作用域加成（session +2.0 / global +0.5）
```

四个权重都没有调优依据。在 8 条测试集上调，我觉得是过拟合。

这个判断对吗？还是说排序本来就该用启发式，不需要数据驱动？

### Q3 · 组块化的信息损失

按实体根聚合，目的是匹配人的 3-5 chunk 容量。但 `order.service.refund` 和
`order.user.profile` 都会被归到 `order`——同一个根不代表语义上该一起出现。

现在的折中是：组块内按分数排序，超上限截断低分项。

更好的做法是什么？评审建议过两级组块（实体 → 主题），但那增加了 token 开销。

### Q4 · Global 与 Session 的冲突该谁赢

现在是「Session 加成更高，但 Global 匹配明显更强时可以浮上来」。

这个阈值怎么定？举个具体冲突：

```
Global:  回答语言 = 默认中文
Session: 这个任务用英文写文档
```

检索出两条，模型看到两条会怎么理解？还是说这类冲突应该在写入时就避免
（比如 Session 里检测到与 Global 冲突就提示）？

### Q5 · dream 的 `conflict` 会无限积压吗

冲突进待审队列等人工处理。如果 dream 频繁产生冲突，队列会变成垃圾堆。

现在没有自动处理。评审建议「超过 7 天未处理的提案在状态栏提醒一次」。

但提醒之后呢？用户可能一直不理。有没有更合理的生命周期设计？

### Q6 · 迟到事件的 `occurred_at` 谁来填

参数已支持，但**没有任何调用方在用**。所有事件现在都是
`occurred_at == recorded_at`。

真实场景是什么？补录历史、导入外部记录、失败重放——这些现在都不存在。

功能是「为将来准备的」。这种预留该保留还是删掉？我倾向保留（无害），但
也可能是在积累未测试的代码路径。

### Q7 · Project 作用域该不该做

评审建议做，用 `cwd + registry.json` 识别。

我担心的点：`cwd` 不一定等于项目身份。用户可能在临时目录操作项目文件，
一个项目可能有多个工作目录，某些工具在系统临时目录执行任务。

评审也承认这点，所以要求「无法识别时留在 Session，不猜测」。

但这样一来 Project 的命中率可能很低，做了等于没用。**怎么判断这个功能
值不值得做？**

### Q8 · 我漏掉了什么

这份文档只写了我知道自己在做什么的部分。更想知道的是**我没意识到的问题**。

比如：这套设计有没有根本性的方向错误？有没有明显过度设计的地方？
有没有一件小事，做了会产生远大于成本的效果？

---

## 八、当前待办（按我理解的优先级）

| 项 | 状态 |
|---|---|
| 测试集扩充 | 未做，8 条不够 |
| Project Registry | 未做，等 Q7 的判断 |
| 记忆晋升（Session → Global） | 未做，评审建议要人工确认 |
| 作用域权限 | 未做 |
| 同义词表 | 未做，低成本高收益 |
| 生命周期（归档/过期/删除） | 未做 |
| 迟到事件接线 | 未做，等 Q6 |

---

## 九、怎么跑起来

```powershell
# 复现评测基线（不需要模型）
python tests\eval_memory.py
python tests\test_memory_scope.py
python tests\test_global_memory.py
```

三套都是纯 CPU，几秒跑完。

需要看具体实现的话，`docs/memory-architecture.md` 有完整设计记录，包括
每一轮改动的原因和被否决的方案。

---

## 十、一句话总结我的困惑

存储结构、版本链、写入防护这些我有信心。

**不确定的是：在 6K 窗口 + 单机 8 GB 这个约束下，检索和排序到底能做到多好，
以及为了那点提升投入的复杂度是否值得。**

如果方向错了，希望早点知道。
