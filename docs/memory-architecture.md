# 记忆架构

> 最后更新：2026-12-05
> 适用：Bonsai Harness（`D:\Tools\bonsai-agent`）
> 目标读者：要修改或扩展记忆逻辑的人

---

## 一、一句话概括

四层磁盘存储 + 双作用域 + 一次检索召回 + 三层强度加权，
**服务一个 8192 token 的窗口（按 6K 规划）**。

窗口小不是缺陷而是约束：正因为装不下历史，才必须把记忆外置到硬盘，
每次只取回 3 个组块。

现在的完整链路是：

```
写入  类型判定 → 来源记账 → 写入防护 → 原子落盘 → 重建索引
检索  同义词扩展 → 2-gram 分词 → 关键词+事件锚点 → 线索回溯
      → 组块化 → 跨作用域合并 → 常驻偏好 → 预算裁剪
整理  dream 五态变更提案 → 冲突进待审 → 生成检索线索
验证  51 条 benchmark（dev/holdout）+ 13 条不变量 + 7 条端到端
```

**这份文档记录的不只是设计，还有被推翻的那部分。** 看第十一节和第二节的
「设计依据」——有些最初的判断活不到今天。

---

## 二、设计前提

### 硬件约束

| 项 | 值 |
|---|---|
| 显存 | 8188 MiB（RTX 4060 Laptop） |
| 模型 | Bonsai 27B，权重占 5.58 GB |
| 启动上下文 | **8192 token**（应用层按 6K 规划） |
| 桌面常驻占用 | ~1 GB |

8192 是这张卡能稳定跑的上限（12288 实测溢出），但**应用层按 6K 规划**——
多出的 2K 是缓冲，不是可用来塞内容的空间。详见下一节。

### 预算策略：启动 8K，按 6K 设计，分页时降级

模型启动在 **8192** 上下文，但应用层**按 6K 规划预算**。

为什么不按 8K 满打满算：8K 已接近这张卡的极限，可用上下文不是稳定值——其他程序一占显存就会分页。分页时框架从**尾部**截断，而尾部正是输出预留区，用户看到的是「模型没说话」，比「模型知道得少」更糟。

多出来的 2K 不是用来塞更多内容，而是**用作缓冲**。

### 两档预算

| 用途 | 设计档 | 安全档 | 可砍？ |
|---|---|---|---|
| 系统提示词 + 工具 schema | 400 | 400 | ❌ 硬 |
| 状态卡 | 500 | 500 | ❌ 硬 |
| 最近对话 | 4 轮 | 2 轮 | ✅ 第二顺位 |
| **检索组块** | **5 个 / 1800 token** | **2 个 / 900 token** | ✅ 第一顺位 |
| 输出预留 | 2000 | 1200 | ❌ **永不** |

**降级顺序是固定的**：

```
1. 检索组块   （知道少一点，还能答）
2. 最近对话   （少一轮，还能答）
3. 输出预留   ← 永不砍，砍了就是沉默
4. 系统+状态卡 ← 永不砍，砍了行为会坏
```

### 运行时压力检测

不是一个静态配置，而是每轮实测：

```python
# worker.py 每次调用后回传
note_context_usage(resp["usage"]["prompt_tokens"])
```

判定：

| 条件 | 动作 |
|---|---|
| prompt ≥ 85% × 窗口 | 切安全档，写 events |
| prompt < 70% × 85% × 窗口 | 才恢复设计档 |

恢复要求更严格（70%），因为分页是**粘性**的——占显存的程序不会在轮次之间自己走开。

实测：

```
prompt=7500 (91%) → safe   组块3→2  轮数4→2  预算1800→900
prompt=3000 (37%) → design 组块2→3  轮数2→4
```

事件日志会记下来，方便事后判断「某次回答质量下降是不是因为分页」：

```
**上下文压力**：prompt 7500 tokens ≥ 6963（窗口 8192），检索降到安全档
**上下文压力解除**：prompt 3000 tokens 回落到 4874 以下
```

### 实测预算占用

| 项 | 占用 |
|---|---|
| 系统提示词 | ~180 token |
| 工具定义（8 个常驻 schema） | ~893 token |
| 工具目录（可展开组） | ~99 token |
| 状态卡 | ~67 token |
| 检索组块（3 个） | ~41 token |
| **输入小计** | **~540 token** |
| 输出预留 | 2000 |

实际远低于设计值，说明上限有充足冗余。

### thinking 与预算的关系

Bonsai 的 thinking 和正文**共用输出额度**。8K 下如果按 4K 时代的 1300 留输出，medium 档的思考很可能把正文挤掉，所以设计档把输出预留抬到 2000。

| 场景 | 等级 |
|---|---|
| 普通对话 | medium 或关闭 |
| 工具调用 | medium |
| dream 整理 | **关闭**（要结构化 JSON，思考会吃掉全部预算） |
| 任何情况 | **不要用 xhigh**——8K 下它可能吃 1500-2000 token |

**检索注入是唯一有弹性的部分**。系统提示词和状态卡是硬的，砍了会坏；检索可以只给 3 个组块。

### 设计依据：哪些成立，哪些被实测推翻

最初的四条类比来自认知科学材料。半年后回看，**两条站住了，两条是错的**。
把结论和证伪过程一起记下来，比只留结论有用。

| 依据 | 现在怎么看 | 落到代码哪 |
|---|---|---|
| 人脑同时只处理 3-5 个组块 | ✅ **成立且有用** | `CHUNK_ROOT_DEFAULT = 3` / `CHUNK_ROOT_MAX = 5` |
| 人脑用事件找时间，不用日期 | ✅ **成立且有用** | `event` 锚点 + 双倍加权 |
| 强化分三层，权重只是最表层且中性 | ⚠️ **概念对，实现空转** | 见下方「三层强度」 |
| 索引只解释可检索性，不解释存储变形 | ❌ **这条误导了我** | 见下方「索引不只是索引」 |

#### 组块数：唯一从头站住的

这条在 benchmark 上验证过：组块数从 3 提到 5 时 Recall 上升、Precision 下降，
说明 3 确实是当前数据量下的合理平衡点。不是隐喻，是可测量的。

`CHUNK_TOTAL_CAP = 480` 字符也是这个约束的延伸——一个组块要塞进"一两眼能扫完"
的内容量。

#### 事件锚点：也站住了

`search()` 里 `event` 命中权重是 2 倍，来源是一条实测：查「退款联调」能命中，
查「12 月 4 日」返回一堆无关记录。日期是事后推导的属性，事件才是人记的东西。

后来加了 `occurred_at` 之后这条依然成立，两者互补：事件负责**找到**，
时间负责**排序**。

#### 三层强度：概念成立，但只有一层有数据

`strength.py` 里确实分了检索路径 / 表征 / 巩固三层，但**只有第一层有真实信号**：

```
L1 检索路径（hit_count + 衰减）  ← 有数据
L2 表征（cues / verified）        ← 字段存在，没有可靠来源
L3 巩固（promote_candidates）     ← 接了 dream，只做排序
```

`reinforce()` 至今没有调用点——没有可靠的「这条是否被实际采用」的信号。
两份外部评审都指出这是「为未验证的假设预留 schema」。

**结论：保留字段但不参与打分**，等出现可观测信号再接。删字段会丢历史数据，
留着不参与计算没有成本。

#### 索引那条：错得最彻底

原话是「索引只解释可检索性，不解释存储与变形」。听起来很对，但它让我把索引
当成了纯派生数据，于是：

```python
def search(query):
    if not os.path.exists(INDEX_MD):
        rebuild_index()      # 只在文件不存在时建
```

第一次写入后索引文件就存在了，**之后写的所有决策永远检索不到**。这个 bug
活了很久，因为「索引是派生的，随时能重建」这个想法让我没去检查它是否新鲜。

现实是：**索引就是检索能力的全部**。它过期一分钟，系统就聋一分钟。

同类错误后来又犯了两次（线索写入不重建索引、跨作用域合并用错键）。
累计三次之后才建立了不变量测试——见第十九节。

#### 后来的依据：不再是类比，而是实测

现在的设计决策主要来自三条：

| 来源 | 影响 |
|---|---|
| 51 条 benchmark（dev/holdout 分离） | 检索参数、同义词表、2-gram 分词 |
| 13 条系统不变量 + 反向注入验证 | 并发、原子写、索引一致性 |
| 端到端测试（7 条，含反证用例） | 常驻偏好必须无条件注入 |

**认知科学给了起点，但没给答案。** 上面每一条最终都是靠测量定下来的，
不是靠隐喻。这也是为什么 `tests/` 下的东西比最初的设计文档更有价值。

---

## 三、四层存储

```
data/memory/
├── key_aliases.json              —   topic_key 别名表        【全局】
├── pressure.json                 —   上下文压力状态          【全局】
└── sessions/
    └── <session_id>/             ← 每个会话一套，互不可见
        ├── state.md              L0  当前状态（TASK / DONE / NEXT）
        ├── decisions.json        L1  结构化决策（可覆盖）
        ├── facts.json            L1  稳定事实
        ├── index.md              L3  检索索引（每行一条）
        ├── entities.json         —   人物卡（小说模式）
        ├── foreshadows.json      —   伏笔表（小说模式）
        ├── narrative.md          —   叙事状态卡（小说模式）
        ├── pending_reviews.json  —   待审队列
        ├── read_cursor.json      —   长文阅读进度
        └── events/
            └── 2026-12-05.md     L2  只追加的证据源
```

### 会话隔离（2026-12-05）

任务记忆按会话隔离：两个会话在做不同项目时，不应看到对方的结论。
「projectA 预算 60 万」这类信息在另一个会话里不仅无用，还会误导。

**实现方式**是重绑模块级路径，而不是给 60 多个调用点传 session id：

```python
mstore.set_session(sid)   # STATE_MD / DECISIONS / FACTS / INDEX_MD / EVENTS_DIR 全部重定向
nv.set_session(sid)       # ENTITIES / FORESHADOWS / narrative.md
wg.set_session(sid)       # REVIEWS
reader.set_session(sid)   # CURSOR_PATH
```

worker 在每次任务开始时调用一次（`_run()` 里，拿到 session_id 之后）。

**两个文件刻意保持全局**：

| 文件 | 为什么全局 |
|---|---|
| `key_aliases.json` | 记录 topic_key 如何归一化（`a.budget` → `projecta.budget`），是**工具知识**，所有会话通用 |
| `pressure.json` | 上下文压力是**机器属性**，与哪个会话无关 |

`migrate_session_scope.py` 提供迁移工具，但**不猜测**旧数据属于哪个会话——猜错比留着更糟。

隔离的代价：**跨会话不连续**。会话 A 说过的结论，会话 B 看不到。用户偏好这类信息应放系统提示或配置文件，不是记忆层。

### L0 — 状态卡（`state.md`）

三行，键值对，**每行强制单行**：

```
TASK: 统计 src 下的 py 文件
DONE: 共 17 个 .py 文件（含子目录）
NEXT: wait for next task
```

**为什么强制单行**：`parse_state()` 每个标签只读一行。早期版本允许 `DONE` 写入多行内容，结果第二行开始变成游离文本污染卡片，`DONE` 实际只保留第一行。

`set_state()` 内部走 `_one_line()`，把换行压成空格并截断 120 字符。

**为什么是键值对而不是叙述**：模型对结构化短状态的理解效率高于一段描述性文字，而且叙述会无界增长。

### L1 — 决策与事实

**决策**（`decisions.json`）：

```json
{
  "D-0007": {
    "topic": "项目A预算",
    "value": "60万",
    "status": "active",
    "ts": "12-04 11:20",
    "topic_key": "projecta.budget",
    "event": "项目A启动会",
    "supersedes": "D-0005"
  }
}
```

**粒度铁律：一条决策 = 一个 `topic_key` = 一个可独立覆盖的维度。**

踩过的坑：早期写成「预算30万；交付日期12月20日」，之后只改日期就必须整条作废。现在拆成两条：

```
D-0007  projecta.budget    = 60万
D-0009  projecta.delivery  = 12月15日
```

改日期时预算不受影响——实测验证过。

**`status` 的四个取值**：

| 值 | 含义 | 谁能进入 |
|---|---|---|
| `active` | 生效中，可被检索 | 写入 / revert 恢复 |
| `superseded` | 被新决策覆盖，不检索 | `write_decision()` 自动 |
| `duplicate` | 去重时判定的重复 | `dedupe` |
| `reverted` | 写入错误，已回滚 | `revert_decision()` |

**reverted 的转移规则**（早期未定义，2026-12-04 补）：

`revert_decision(did, reason)` 沿 `supersedes` 链**回退恰好一步**，把被覆盖的条目恢复 `active`，除非该维度已被其他 active 条目接管。

例：

```
D-0001  superseded  50万
D-0002  superseded  60万
D-0003  active      错误值99万

revert_decision("D-0003")
→ D-0003  reverted   错误值99万
→ D-0002  active     60万        ← 回退一步，不是全部回滚
```

**为什么只退一步**：用户要撤销的是"最后一次错误写入"，不是要回到最初状态。全退会丢掉中间的正确演进。

**supersede 是写入的副作用**，不是模型的职责。`write_decision()` 内部按以下顺序找覆盖目标：

1. 显式传入的 `supersedes`
2. 同 `topic_key` 的 active 条目
3. 同 `topic` 字符串的 active 条目

全部确定性，不做语义猜测。

**幂等**：同 key 同值不新建行（`_same_value()` 会 unicode 归一化后比较）。

**事实**（`facts.json`）：没有 key/dimension 结构的稳定信息，如路径、版本号。

```json
{
  "项目路径": {
    "value": "D:\\work\\puppet",
    "ts": "12-04 10:00",
    "history": [
      {"value": "D:\\work\\puppet-old", "ts": "11-28 09:00", "replaced": "12-04 10:00"}
    ]
  }
}
```

**facts 也有纠错机制**（早期缺失，2026-12-04 补）：

- `write_fact()` 覆盖前把旧值压入 `history`（最多 10 条）
- `fact_history(key)` 读历史
- `revert_fact(key, steps)` 逐步回退

设计上比 decisions 轻：facts 不竞争，只有"纠正"没有"supersede"，所以用历史列表而非状态机。但同样不允许静默覆盖——否则路径写错、版本号过时都无法回溯。

### L2 — 事件日志（`events/YYYY-MM-DD.md`）

**只追加，永不删除，永不重写。**

```markdown
**11:50 turn**
**U**：项目C预算120万，负责人王五。记录一下。
**A**：已记录两条。

**11:50 toolcards**
**工具卡片**：
- [T-9a8d6b87] write_decision(...) -> ok=True, id=D-0014
```

**作用**：证据锚点。decision 是重构后的结论，可能被后续覆盖改错；events 是原始痕迹，保证 `dream` 整理错了能重来。

**不整体注入窗口**。只在检索时用来算「这条结论有几处证据」（`evidence_count`）。

### L3 — 索引（`index.md`）

每行一条，纯关键词可命中：

```
[D-0007] 项目A预算: 60万 | key:projecta.budget | ev:项目A启动会 | tags:项目,预算
[F:项目路径] D:\work\puppet | key:- | ev:- | tags:项目,路径,work
```

**为什么单行**：索引只做入口，不承担事实。多行 frontmatter 会让索引本身变成需要读的文件，违背「先命中再取内容」。

`rebuild_index()` 在每次写决策/事实后自动重建。只收 `active` 条目。

---

## 四、检索：从关键词到组块

### 完整流程

```
用户任务
  ↓
search()          关键词匹配 index.md，事件锚点双倍加权，乘强度权重
  ↓
_matched_rows()   命中的索引行还原为结构化记录（决策记录 / 事实）
  ↓
_root_of()        提取实体根：projecta.budget → projecta
  ↓
build_chunks()    按根分组，每组压成一行多维度
  ↓
recall_block()    拼成 [MEM] 块，最多 3 个组块
  ↓
注入系统提示词
```

### 权重计算

`search()` 的排序键是三段：

```python
score = (关键词命中数 + 2 × 事件命中数) × 强度权重
排序： score 降序 → 事件命中降序 → 行号降序（近因）
```

**事件双倍加权**的依据：人脑用事件找时间。实测同一批数据：

| 检索词 | 命中 |
|---|---|
| 「退款 联调」（事件） | 2 条，`ev=2` |
| 「12月4日」（日期） | **0 条** |

### 组块化（关键）

**改前**——两条散装片段，还带原文粘贴：

```
· D-0014: 项目C预算: 120万  (证据: 负责人 王五。## 11:50 toolcards **工具卡片**...)
· D-0013: 项目B预算: 85万
```

**改后**——三个组块，每个实体一行：

```
· [projectb] delivery=1月15日; owner=李四; budget=85万
· [projecta] delivery=12月15日; budget=60万
· [projectc] owner=王五; budget=120万
```

**收益**：

| 维度 | 改前 | 改后 |
|---|---|---|
| 信息单元 | 2 条零散事实 | 3 个完整实体 |
| 每个实体的维度数 | 1 | 2-3 |
| 原文污染 | 有（120 字符 transcript） | 无 |

**预算**：

```python
CHUNK_ROOT_MAX     = 5   # 绝对上限（人脑 3-5 组块）
CHUNK_ROOT_DEFAULT = 3   # 常规轮次
CHUNK_VALUE_CAP    = 80  # 单维度截断（6K 下从 60 提到 80）
CHUNK_TOTAL_CAP    = 480  # 2026-12-06 从 320 提到 480（组块要带完整 topic）
```

### 运行时 token 预算守卫

字符上限（`CHUNK_TOTAL_CAP=480`）只是 token 的粗略代理——中文约 1.5-2 字符/token，英文约 4 字符/token。所以 `recall_block()` 出口有一道硬校验：

```python
MEM_TOKEN_BUDGET = 1800

def estimate_tokens(text):
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk + (len(text) - cjk) // 4

# 超预算就按优先级从尾部丢组块
while kept:
    block = "[MEM]\n" + "\n".join("· " + c for c in kept)
    if estimate_tokens(block) <= budget:
        return block
    kept.pop()
```

**为什么要自己兜底**：超预算时框架会从**尾部**截断，而尾部是输出预留区——等于砍掉模型的回答空间，而不是丢一条低优先级记忆。自己丢组块是可控的等价替代。

实测裁剪行为：

| budget | 保留组块 | est |
|---|---|---|
| 999 | 3 | 41 |
| 30 | 2 | 30 |
| 20 | 1 | 17 |
| 12 | 0 | 0 |

最高分的组块永远优先保留。

### 空手而归是特性

没命中就返回空列表，不注入占位内容。

**未命中的记忆不消耗 token**，这是小窗口下唯一可持续的「无限记忆」幻觉。

---

## 五、三层强度

### 为什么要分三层

如果只加一个命中计数器，那模型的是「优先级」，不是「记忆强度」。文档明确指出强化在三层同时发生，而权重是**最表层、最容易模拟、也最容易强化错误**的那层。

### L1 — 检索路径

**命中计数**：

```python
hit_w = log1p(hit)      # 0, .69, 1.10, 1.39... 饱和增长
```

用 log 是因为线性增长会让一条老记忆永久霸榜。

**间隔效应**：

```python
SPACING_MIN_HOURS = 6.0
```

同一 6 小时内的重复召回**不涨权重**，只刷新时间戳。

依据：分散重复比集中重复有效（每次之间发生了离线巩固）。如果在一次会话里反复命中同一条就猛涨分，模型的是「被反复搜索」而不是「重要」。

**衰减**：

```python
HALF_LIFE_DAYS = 14.0
decay = 0.5 ** (age_days / 14)
```

从未用过的条目从 `0.35` 起步（存在但弱），用过的新鲜条目从 `1.0` 起。

### L2 — 表征

**线索累积**：每次成功召回可以带上当时的表面形式，最多 8 个。

```python
cue_w = 0.15 * min(len(cues), 6)
```

依据：皮层表征会变得多线索冗余。一个概念被「退款」「联调」「幂等」都触发过，就比只有一个入口的概念更容易召回。

**验证计数**：结论被新证据再次确认。

```python
ver_w = 0.25 * min(verified, 4)
```

这是内容质量的代理指标——权重说「召回得多」，验证说「核对过」。

### L3 — 系统巩固

`promote_candidates(min_hit=3, min_verified=2)` 返回强度够高的条目。

**已接线**（2026-12-04）：`run_dream()` 在组装 prompt 前调用它，把高权重条目在 active 列表里标注出来：

```
D-0007 | key:projecta.budget | 项目A预算 = 60万   <-- 高权重(命中5/验证2)
```

效果是**整理时的检查优先级**：这些条目反复被用到，值得优先检查是否该合并、拆分或提升为 fact。不改变 dream 的整体流程，只加一个排序信号。

**注意**：加权是 L1，知道**何时该重写结构**是 L3，这个决定属于 dream，不属于 strength。接线前 L3 只是个统计函数，强度模型实际退化成两层。

### 完整公式

```python
score = (1.0 + log1p(hit) + 0.15*min(cues,6) + 0.25*min(verified,4)) * decay
```

上限约 3.1。再乘查询匹配分才是最终排序键。

实测：

```
D-0001 召回 5 次  hit=5  score=3.09
D-0002 未召回      hit=0  score=0.35
检索排序：D-0001 从 1.05 反超到 9.28
```

### 关键：强度中性

**这是最容易搞错的一点。**

实测：一条错误决策（「不需要幂等」）反复召回 5 次后 `score=2.94`，与正确内容**同权**。

这意味着：

- 加权机制**不保证**强化的是对的东西（illusory truth effect）
- 正确性必须靠 events 证据源和 supersede 兜底
- **绝不能**让 `search()` 自动记召回

### 只记成功召回

`reinforce(ids, cues)` **必须显式调用**，只在这轮真的用到了记忆之后。

| 概念 | 定义 | 是否涨分 |
|---|---|---|
| 暴露 | 在索引里被关键词匹配到 | ❌ |
| 成功提取 | 注入的内容实际影响了答案 | ✅ |

文档明确说：重复阅读带来的熟悉感（fluency）不等于可检索性。

**当前 `reinforce()` 没有调用点**，这是刻意的。判断「这轮是否真用到了记忆」没有可靠的自动方法，误记等于把暴露当提取——正是文档警告的错误。宁可先不记。

---

## 六、写入防护（`write_guard.py`）

自主写入会把粒度混乱指数级放大，所以在写入前加一道确定性校验。

### 四种判定

| verdict | 条件 | 行为 |
|---|---|---|
| `accept` | key 规范，值单维度 | 写入 |
| `alias` | key 碎片可归并 | 归并后写入 |
| `reject` | 值含多个维度 / key 为空 | 拒绝，返回拆分建议 |
| `review` | key 缺维度段 | 进待审队列，不污染库 |

### 多维度检测

```python
count_dimensions("预算30万；交付日期12月20日")  # → 2
```

按 `；` `;` `、` 切分，检查每段是否像真实赋值（含数字/金额/时间单位）。

命中就拒绝，并在返回值里给出 `segments: ["预算30万", "交付日期12月20日"]`，让模型知道怎么拆。

### key 碎片归并

```python
squash("project.a.budget") == squash("projecta.budget")  # "projectabudget"
```

压缩后相同就归并到已存在的 key，记入 `key_aliases.json`。

用例：

| 输入 | 结果 |
|---|---|
| `projectA.budget` | `projecta.budget` |
| `project.a.budget` | 归并 |
| `project-a-budget` | 归并 |
| `budget` | review（缺维度） |
| `""` | reject |

---

## 七、整理（`dream.py`）

### 触发条件

任一满足：

- 新增事件 ≥ 8 条
- 空闲 ≥ 6 小时且有待整理事件
- 显式 `--force`

### 关键：游标必须切输入

**踩过的坑**：早期每次重读全部历史，把旧值当新信息重新提取，覆盖了当前正确值。

实例：预算已改到 60万，dream 从旧事件翻出 50万 又写了一遍。

修法：`read_events_since(skip_turns)` 按块切片，游标推进**实际消费**的块数。

**游标只计数不切片是错的**——这是数据静默回退的根源。

### 提取写入必须过 write_guard

**早期缺陷**（2026-12-04 修）：`dream.py` 直接调 `m4.write_decision()`，**绕过了 write_guard**。

后果很具体：模型输出「预算30万；交付日期12月20日」这种多维度值会直接进库，粒度铁律在**唯一无人值守的路径上失效**。

现在：

```python
verdict = wg.check(tkey, topic, value, m4.load_decisions())

if verdict["verdict"] == "reject":
    segs = verdict.get("segments") or []
    if len(segs) >= 2:
        # 按 segments 拆分重试，每段一条决策
        for i, seg in enumerate(segs, 1):
            ...
    else:
        rejected_d.append(...)      # 无法拆分的进拒绝列表
```

**reject 时不丢弃**，而是用返回的 `segments` 做二次拆分。拆分后的 key 加索引后缀（`projecta.budget.1`、`.2`）。

review 判定进待审队列，和实时写入一致。

### 两阶段输出

| 阶段 | 输出 | 是否执行 |
|---|---|---|
| 提取 | 新决策 / 新事实 | ✅ 写入（过 write_guard） |
| 合并建议 | `[{keep, drop, reason}]` | ❌ 只建议 |

合并只建议不执行，观察够了再开自动。

### thinking 必须关

```python
"chat_template_kwargs": {"enable_thinking": False}
```

不加的表现：返回空字符串。日志显示 `n_gen=800` 但 content 为空——800 token 全花在思考上，正文一个字没出。

加了之后同一个请求只用了 6 token 就输出正确 JSON。

---

## 八、场景 Profile（2026-12-04）

### 两个正交的维度

预算现在是两维的，两者独立：

| 维度 | 取值 | 由谁决定 |
|---|---|---|
| **Tier** | design / safe | 机器压力（`note_context_usage` 实测） |
| **Profile** | general / novel | 任务类型（用户选择） |

Tier 决定「收紧多少」，Profile 决定「内部怎么分配」。两者都遵守同一条纪律：

```
输入 + 输出预留 <= 6000
输出预留 >= 2000
```

校验在 `profiles.validate()`，不满足就报错，而不是运行时静默变形。

### 两套 Profile

| 用途 | general | novel |
|---|---|---|
| 系统 + 状态 | 900 | 900 |
| 最近对话 | **1200** | **0** |
| 原文块 | — | **2500** |
| 检索 | **1800** | **500** |
| 组块上限 | 5 | 2 |
| 输出预留 | 2000 | 2000 |
| **合计** | **5900** | **5900** |

**总盘子完全相同，只是拼图换了位置。**

### 小说模式为什么敢这么调

**砍掉最近对话**：读长文是单向流，没有「多轮对话」可言。原文块本身就是当前唯一的上下文，读完提炼进状态卡后原文就该丢掉。状态卡代替了历史。

**检索从 1800 砍到 500**：通用任务里用户随时可能跨领域提问；读小说时任务极度聚焦（读懂当前 1500 字），只需拉当前出场人物的卡片。

**原文块 2500 不能砍**：砍了就没得读，所以它不在降级阶梯里。

### 降级阶梯

```
1. 检索     1800 → 900（general） / 500 → 300（novel）
2. 最近对话  1200 → 600，4 轮 → 2 轮
3. 伏笔     400 → 200
4. 原文块   ← 永不砍
5. 输出预留 ← 永不砍（低于 2000 时 medium 的思考会挤掉正文）
```

### 叙事记忆层（`src/memory/narrative.py`）

小说的记忆结构和代码任务不同。代码记「决策和事实」，小说记「叙事状态、人物关系、伏笔」。

| 层 | 文件 | 内容 |
|---|---|---|
| L0 | `narrative.md` | READ / SCENE / CAST / CONFLICT / LAST |
| L1 | `entities.json` | 人物卡，关系**版本化** |
| L1.5 | `foreshadows.json` | 伏笔埋设/回收 |
| L2 | `events/<book>/<ch>.md` | 原文块，只追加 |
| L3 | 关键词索引 | 按人物/地点/事件，**不按章节号** |

**L0 叙事状态卡**：

```
READ: 第12章第3段
SCENE: 医院走廊，深夜
CAST: 林夏、陈默
CONFLICT: 林夏发现陈默隐瞒了诊断书
LAST: 陈默说"我只是不想你担心"后转身离开
```

**L1 关系版本化**——最容易做错的一点。林夏对陈默从「信任」变成「信任动摇」是**变化**，不是替换：

```python
add_relation("林夏", "陈默", "恋人", "信任", "第1章")
add_relation("林夏", "陈默", "恋人", "信任动摇", "第12章")
# 内部：旧行打上 until="第12章"，新行追加
# current_relations("林夏") 只返回活的"信任动摇"
```

实测：保留 2 条历史，当前只取最新状态。

**读者认知 vs 角色认知**——信息不对称是小说的张力来源：

```json
"林夏": {
  "knowledge": ["知道陈默隐瞒病情"],
  "unknown_to_character": ["陈默已确诊"]
}
```

混淆这两者，回答「林夏现在知道什么」会剧透或答错。

**L1.5 伏笔追踪**：

```json
"F-007": {"desc": "陈默抽屉里的药瓶", "planted": "第3章", "status": "unresolved"}
"F-003": {"desc": "母亲的旧照片", "planted": "第1章", "status": "resolved",
          "resolved_at": "第9章", "payoff": "照片背面有地址"}
```

不追踪伏笔，读到后面会漏掉作者的暗示。

### 分块：按段落切，不按字数切

```python
split_blocks(text, chars=1500)
```

硬按字符数切会落在句子中间，模型从断裂处开始读会误读。累计整段直到超过上限，保证每块开头是自然边界。

8K 下原文块预算约 2500 token ≈ 1200-1600 中文字。30 万字的小说约 200-250 块，也就是 200-250 次调用——这是 8K 读长篇的真实成本。

### 三个必须防的坑

| 坑 | 后果 | 防法 |
|---|---|---|
| 只存摘要不留原文 | 人物关系提炼错了无法回溯 | L2 原文块只追加，永不改写 |
| 关系覆盖而非版本化 | 丢掉「变化」这个信息 | `relations` 数组带 `since`/`until` |
| 混淆读者已知与角色已知 | 回答角色认知时剧透或答错 | 两个独立字段 |

### UI

模型面板新增「场景」下拉，切换即写入 `settings.json`，下个任务生效。状态栏显示当前 profile 的完整预算分配。

---

## 九、调用点

三处组装系统提示词。**记忆读取的接口仍然不统一，但缺口比 Memory 2.1 时小了。**

| 文件 | 场景 | 记忆接口 | 工具参数修复 |
|---|---|---|---|
| `src/ui/worker.py` | GUI 发任务 | `build_scoped_chunks` + `always_on_preferences` | ✅ 共享 |
| `src/control_api.py` | HTTP `/task` | `build_chunks`（单作用域） | ✅ 共享 |
| `src/harness.py` | CLI 模式 | `build_chunks`（单作用域） | ⚠️ 独立实现 |

### 9.1 记忆读取：GUI 仍是唯一完整的

```python
# worker.py —— 跨作用域 + 会话归属 + 常驻偏好
chunks = mstore.build_scoped_chunks(task, session_id=sid,
                                    include_global=True,
                                    max_roots=prof["chunk_roots"])
pref_lines, _ = mstore.always_on_preferences(session_id=sid)

system_parts = [SYSTEM_PROMPT, "[STATE] " + state_line]
if pref_lines:
    system_parts.append("[PREFS]\n" + "\n".join("· " + x for x in pref_lines))
if snippets:
    system_parts.append("[MEM]\n" + "\n".join("· " + s for s in snippets))
```

`control_api.py` 和 `harness.py` 仍是：

```python
chunks = mstore.build_chunks(task)      # 只读当前会话，不读 Global
snippets = [c["text"] for c in chunks]
```

**后果**：这两个入口读不到 Global 偏好，也拿不到常驻 `[PREFS]`（语言、
详细度对它们无效）。不是设计取舍，是没修的遗留。

### 9.2 工具参数修复：两条主路径已统一

这个缺口在 2026-12-07 补上了。之前 `control_api.py` 有一套**独立的 agent
循环**，所有 JSON 修复只存在于 `worker.TaskWorker` 里 —— 于是在 GUI 修好的
东西，在 DSH 那条路上照样失败。

现在修复逻辑在 `src/core/toolargs.py`，`worker` 和 `control_api` 都调它。
`harness.py` 仍是独立实现（它很少用，且改动风险高于收益）。

### 9.3 工具定义占用同一份窗口

这是记忆预算和工具预算的交叉点，必须一起看。

| 项 | token |
|---|---|
| 系统提示词 | ~180 |
| 工具 schema（8 个常驻） | 893 |
| 工具目录（折叠组清单） | 99 |
| **固定开销合计** | **~1172** |

相对于 7200 的安全线，固定开销占 16%。工具从 4 个涨到 12 个的过程中，
`schema` 一度达到 1549 token（19%），2026-12-07 用「常驻 + 按需展开」降到
893（见 `tool-architecture.md`）。

**记忆层能用的余量因此是「7200 − 固定开销 − 对话历史 − 输出预留」**。
检索预算设 1800 是上限，实测平均只用 8-42 token，所以工具增长没有实际挤压
检索 —— 但如果将来把工具定义继续堆上去，先被挤掉的是对话历史。

## 十、公开 API

### `memory_store`

| 函数 | 用途 |
|---|---|
| `parse_state()` / `set_state(task, done, nxt)` | L0 读写 |
| `write_decision(topic, value, topic_key, event)` | L1 写入（自动 supersede） |
| `write_fact(key, value, source)` | L1 事实（带历史） |
| `fact_history(key)` | 读事实历史 |
| `revert_fact(key, steps)` | 事实回退 |
| `revert_decision(did, reason)` | 决策回滚（沿链退一步） |
| `append_event(text, role)` | L2 追加 |
| `rebuild_index()` | L3 重建 |
| `search(query, top_k)` | 关键词检索（返回索引行） |
| `resolve(line)` | 索引行 → 片段（证据只报计数） |
| `build_chunks(query, max_roots)` | 单作用域组块召回 |
| `build_scoped_chunks(query, session_id, include_global)` | **跨作用域组块召回（推荐）** |
| `always_on_preferences(session_id)` | 常驻偏好块（不参与相关性） |
| `recall_block(query, token_budget)` | 直接返回 `[MEM]` 块（带预算守卫） |
| `estimate_tokens(text)` | 混合中英文的 token 估算 |
| `reinforce(ids, cues)` | 记录成功召回（**当前 0 调用点**） |
| `verification_bonus(did)` | L2 验证计数 |
| `promotion_candidates()` | L3 提升候选 |
| `active_decisions()` | 所有 active 条目 |

作用域相关（Memory 2.1 起）：

| 函数 | 用途 |
|---|---|
| `get_store(scope, scope_id)` | 取得一个 `MemoryStore`（session / global / project） |
| `store.activate()` | 上下文管理器，把模块级路径绑到该作用域 |
| `session_scope(sid)` | 同上，快捷形式 |
| `set_root(path)` | 换记忆根目录并重算全部派生路径 |
| `set_session(sid)` | 兼容层，等价于 session 作用域的绑定 |

类型与来源（Memory 2.0 起）：

| 常量 / 函数 | 用途 |
|---|---|
| `infer_type(topic_key, topic, value)` | 推断 `memory_type` |
| `MEMORY_TYPES` | `preference` / `constraint` / `fact` / `note` |
| `ALWAYS_ON_TYPES` | 目前只有 `preference` |
| `SOURCE_WEIGHTS` | 5 种来源的可信度 |
| `AUTHORITY_THRESHOLD = 0.85` | 低于它的来源不能单独覆盖 |
| `MemoryCorruptError` | 文件损坏时抛出，不静默返回空 |

### `strength`

| 函数 | 用途 |
|---|---|
| `score(did)` | L1 检索权重 |
| `record_recall(did, cues)` | 记一次成功召回（含间隔判定） |
| `record_verification(did)` | L2 验证 |
| `decay_factor(last_ts)` | 衰减因子 |
| `promote_candidates()` | L3 候选 |
| `stats()` | 统计 |

### `write_guard`

| 函数 | 用途 |
|---|---|
| `check(key, topic, value, decisions)` | 四态判定 |
| `queue_review(...)` | 进待审队列 |
| `list_reviews()` | 读待审 |

### `dream`

| 函数 | 用途 |
|---|---|
| `should_run(events, hours)` | 是否该跑 |
| `run_dream(force)` | 执行整理 |

---

## 十一、已知限制

按「现在还成不成立」分类，因为有几条已经被实测推翻。

### 仍然成立

| 项 | 状态 |
|---|---|
| `reinforce()` 无调用点 | 全项目 0 次调用。缺可靠的「这条是否被采用」信号，故意留空 |
| 检索靠关键词，无向量 | 线索层实测 dev 100% / holdout 0%，证明字面方案有天花板（见十七） |
| 合并建议要人工确认 | 错误合并的代价覆盖不了收益 |
| 衰减 14 天统一 | 长期项目可能偏短，但无数据前不改 |
| 事件日志按日期分文件 | 几十个文件没问题，上百个时需日期→锚点映射 |
| 线索层不泛化 | 只覆盖「预先想到的说法」，不是可以修的缺陷（见十七） |
| 跨作用域比较的是写入序 | Session 的 `#10` 和 Global 的 `#10` 不是同一条时间线，不能跨作用域比大小 |

### 已被实测推翻

| 曾经的担心 | 实测 |
|---|---|
| **索引全量重建会成为瓶颈** | 1.5 ms（200 条）。真正慢的是打分函数每次读文件，已修（见二十） |
| **`_root_of()` 粒度粗是问题** | 是问题但不是当前瓶颈。组块内已按分数排序，颗粒度调整排在数据之后 |
| **关键词检索需要 BM25** | 2-gram + 同义词把 Recall 从 0.86 提到 0.98，BM25 的边际收益未证明 |

### 遗留的不一致（不是设计取舍）

| 项 | 说明 |
|---|---|
| CLI / HTTP 入口没接入新机制 | 仍用 `build_chunks`，读不到 Global 偏好和 `[PREFS]`（见第九节） |
| key 归并只记日志 | `squash()` 理论上可能合并语义无关的 key（`ab.c` 与 `a.bc` 都变 `abc`），概率极低，先进日志观察 |

---

## 十二、Memory 2.0 — P0 加固（2026-12-05）

外部评审（三份文档）的核心结论：**瓶颈已不是存储容量，而是记忆的
真实性、检索召回质量、状态冲突处理、跨会话组织。**

评审给出的四个阶段：

| 优先级 | 内容 |
|---|---|
| **P0** | 并发隔离、预算单一来源、评测基线 |
| P1 | 来源追踪与可信度、dream 变更提案、Global/Project/Session |
| P2 | BM25 混合检索、两级组块、强度模型收敛 |
| P3 | 生命周期管理（归档/失效/删除）、关系边 |

**本轮只做了 P0 的三项**，其余留待后续。

### P0-1 并发安全

**问题**：路径是模块级变量，`set_session()` 直接重绑。实测这个应用同时
可以有 **TaskWorker + 4 处 BgWorker + SnapWorker** 并行：

```
线程 A: set_session("A")
线程 B: set_session("B")
线程 A: write_decision(...)   ← 写进了 B 的目录
```

**修法**：加 `_SESSION_LOCK`（RLock），worker 在整轮任务期间持有：

```python
# memory_store.py
_SESSION_LOCK = threading.RLock()

class session_scope:
    def __enter__(self):
        _SESSION_LOCK.acquire()
        set_session(self._sid)
    def __exit__(self, *exc):
        set_session(None)
        _SESSION_LOCK.release()

# worker.py _run()
mstore._SESSION_LOCK.acquire()
self._session_locked = True
mstore.set_session(sid)
...

# worker.py run() 的 finally
if self._session_locked:
    mstore.set_session(None)
    mstore._SESSION_LOCK.release()
```

**为什么持整轮而不是只持绑定那一下**：其他 worker 会在本轮中途重绑路径。

**实测**：6 线程并发各写自己的会话，全部落到正确目录。

完整的解法是实例化 `MemoryStore(scope=...)`，但要改约 60 个调用点。
锁在本代码库的访问模式（短、同步的文件操作）下给出同等保证。

### P0-2 预算单一来源

**问题**：`tier_budget()` 读模块级 `MEM_TOKEN_BUDGET`，worker 另外调
`profiles.resolve()` —— 两个独立数字恰好都等于 1800，改一个就会静默不一致。

**修法**：`tier_budget()` / `tier_roots()` 委托给 `profiles.py`：

```python
def tier_budget(profile="general"):
    import profiles as _p
    return _p.resolve(profile, current_tier())["retrieval"]
```

`MEM_TOKEN_BUDGET` 降级为「profiles 无法导入时的兜底」。

`profiles.py` 现在是预算表的**唯一真源**。

### P0-3 写入原子性

**问题**：`open(path, "w")` 先截断再写。进程在两者之间死掉（Ctrl-C、
OOM、崩溃），`decisions.json` 就是空文件或半截 —— 而它是所有决策的唯一副本。

**修法**：tmp + `os.replace`（同卷上原子）：

```python
def _atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
```

覆盖了 `save_decisions` / `save_facts` / `write_state` / pressure。
现在全文件只剩原子写内部一处 `json.dump`。

**实测**：存在残留 `.tmp` 时原文件仍可正常解析。

### 尚未做（评审建议，按优先级）

> 这一节记录 2026-12-05 当时的状态。下表的多数项后来已完成——
> 评测基线、来源追踪、dream 五态提案、Global 作用域都已落地，
> 见第十三、十四、十五节。保留原文是为了看清哪些建议被采纳、顺序如何。

| 项 | 说明 |
|---|---|
| 评测基线 | 固定测试集 + Recall@K/Precision@K/MRR/Token Cost。**评审认为这比继续加功能更重要** |
| 来源追踪 | 每条加 `source_type` / `confidence` / `verification_status`，把「强度」和「可信度」分开 |
| dream 变更提案 | 现在「值与 active 不同就跳过」会漏掉合法更新。应改为 new/update/confirm/conflict/ignore 五态 |
| Global/Project 作用域 | 用户偏好、项目约定这类「跨会话但非全局」的信息目前无处安放 |
| BM25 检索 | 替代纯子串匹配，配同义词表 |
| 两级组块 | `order.service.refund` 归到 `order` 粒度过粗，应到 `order.service` |

**评审明确建议不要动**：向量数据库、事件日志不可变、dream 自动合并、
为了塞满 8K 增加注入量、增加更多强度参数。

---

## 十三、Memory 2.0 — P1 dream 变更提案（2026-12-05）

### 原来的问题

旧逻辑是 **「提取值与 active 不同 → 跳过」**：

```python
if cur and not m4._same_value(cur.get("value", ""), value):
    skipped_d.append(...)
    continue
```

它能防住旧事件复活已被覆盖的值，但**对合法变更同样失聪**。用户把预算
从 60 万改成 80 万，那个 80 万会和「12 月 1 日的旧日志重放」被同样丢弃。

这是评审 Q4 指出的核心缺陷。

### 新设计：五态变更提案

每次提取先分类，再决定动作。分类是**确定性**的——只看来源和值在事件流
中的位置，不再问模型一次。

| 状态 | 条件 | 动作 |
|---|---|---|
| `new` | 该 key 无 active 记录 | 直接写入 |
| `confirm` | 与现值相同 | 记确认，不新增行 |
| `update` | 新值在事件流中**位置更晚** | 写入并 supersede 旧值 |
| `conflict` | 无法定位，或同位置两个不同值 | **进待审队列，不动 active** |
| `ignore` | 新值位置**更早** | 跳过（这才是真正的重放） |

### 凭什么判断「更晚」

不靠时间戳（事件日志按日期分文件，同一天内无序号），而是**值出现在第几个
事件块**——这个信息已经在证据里，是事实不是推断。

```python
def _build_event_seqs(raw_text, decisions):
    """Map ("dec", value) -> 该值首次出现的事件块序号"""
    blocks = raw_text.split("\n\n")
    seqs = {}
    for idx, blk in enumerate(blocks, start=1):
        for d in decisions:
            v = (d.get("value") or "").strip()
            if v and v in blk:
                seqs.setdefault(("dec", v), idx)   # 保留首次出现
    return seqs
```

判定：

```python
if cur is None:              new
elif same_value(cur, value): confirm
elif sv is None:             conflict    # 新值定位不到，不敢猜
elif sc is None:             update      # 现值不在流里，新值至少有锚点
elif sv > sc:                update      # 新值更晚，合法变更
elif sv < sc:                ignore      # 新值更早，旧事件重放
else:                        conflict    # 同一位置两个不同值
```

**为什么保留首次出现**：同一个值可能在事件流里被多次重述，取首次才能反映
它真正进入系统的时间。

### conflict 的处理

不丢弃、不写入，进 `write_guard` 的待审队列：

```python
_wg.queue_review(verdict["key"], topic, value,
                 ["dream 变更提案：%s" % proposal["reason"]])
```

用户看到的是：

```
[0] proja.budget = 99万
     · dream 变更提案：新值在事件流中未定位，无法判断新旧
```

批准后仍要过 `check()`，驳回则丢弃。

### 验证

六种场景（临时数据）：

```
无记录        new      无现有记录
同值          confirm  与现值一致
新值更晚      update   新值(第5块)晚于现值(第2块)
新值更早      ignore   新值(第3块)早于现值(第8块)，疑似旧事件重放
无法定位      conflict 新值在事件流中未定位，无法判断新旧
同位置冲突    conflict 同一位置出现两个不同值
```

版本链完整性：

```
D-0001  superseded  60万  supersedes=-
D-0002  active      80万  supersedes=D-0001
```

冲突不污染数据：

```
分类 conflict → 入待审 1 条，active 仍是 60万 ✅
```

### 日志格式

```text
## 2026-12-05 21:20  整理 12 轮
- 决策 D-0021: 项目A预算 = 80万 (覆盖 D-0007)
- 确认 projb.owner = 李四（与现值一致）
- 待审 proja.budget = 99万（现值 60万，新值在事件流中未定位）
- 跳过 proja.budget = 50万（现值 60万，新值(第3块)早于现值(第8块)）
```

### 仍未做

> 当时的三个待办。其中 `source_type` 和 `occurred_at` 后来都做了，
> 关系边仍未做。

| 项 | 评审建议 |
|---|---|
| `source_type` / `confidence` | 现在是按位置判断，没有来源权重。用户明确拍板 vs 讨论提及，应有不同权威度 |
| `occurred_at` / `recorded_at` | 事件应有独立的发生时间与记录时间，才能处理迟到事件 |
| 关系边 | `depends_on` / `contradicts` / `derived_from`，用于核心决策变更时检查下游 |

---

## 十四、Memory 2.0 — 事件时序与评测基线（2026-12-05）

### 1. 事件序号与双时间戳

**问题**：事件头只有 `HH:MM`，同一分钟内的两个事件无法排序。dream 只能拿
「值出现在第几个文本块」当替代——那是日志怎么切块的属性，不是事情何时
发生的属性。

**现在每个事件带**：

```text
## 21:56 user #3
<!-- occurred_at=2026-12-05T21:56:58 recorded_at=2026-12-05T21:56:58 -->
预算调整到80万
```

| 字段 | 含义 |
|---|---|
| `#3` | 会话内单调递增序号，跨进程持久化（`_seq.txt`） |
| `occurred_at` | 事情**发生**的时间，调用方可以指定 |
| `recorded_at` | 本进程**写入**的时间 |

两者分开是因为**迟到事件**：一条补录的旧事件 `recorded_at` 很新，但
`occurred_at` 很旧，排序必须用后者，否则一条补录的旧值会盖掉真正的新值。

`event_meta()` 解析出 `[{seq, time, role, occurred_at, body}]`，dream 用它
替代块序号。

### 2. 组块内容修正

**问题**：组块只用了维度名，丢了 topic。

```
[proja] budget=60万; delivery=12月15日
```

`budget=60万` 没说是**哪个** budget。实测更严重：6 条决策的完整数据集只产出
**30 token**，而预算给了 1800（使用率 1.7%）——组块精简到几乎没有信息量。

**现在**：

```
[proja] 项目A预算(budget)=60万; 项目A交付(delivery)=12月15日
```

保留可读名 + 精确维度。`CHUNK_TOTAL_CAP` 从 320 提到 480 容纳它。

效果：平均 token 22 → 42，召回率不变。

### 3. 评测基线

`tests/eval_memory.py`——不需要加载模型，纯 CPU 秒级跑完。

```bash
python tests\eval_memory.py
```

**为什么需要**：这个代码库里的每个参数——来源权重、0.85 权威阈值、
14 天半衰期、组块上限、检索预算——都是推理出来的，没有一个是测出来的。
没有固定测试集，改动之后无法判断是变好还是只是数字动了。

**指标，以及为什么不只看召回**：

| 指标 | 作用 |
|---|---|
| Recall@K | 正确的记忆有没有被召回 |
| Precision@K | 召回的有多少相关 |
| MRR | 正确的排在第几 |
| **过时值召回率** | 已被覆盖的值有没有被返回（必须为 0） |
| Token 成本 | 这次检索花掉多少上下文 |

只看召回是陷阱：把一切都塞进去能拉满召回，precision 崩了，回答反而更差。

**基线（2026-12-05）**：

```
召回率 Recall@K   1.00  (6/6)
MRR              0.722
过时值召回率      0.00
平均 token       42
变更分类正确率    6/6
```

**评测立刻抓到一个问题**——但问题在测试用例而非代码：

`ignore-earlier` 用例返回 `update`，看着像 bug。查下来是 fixture 写反了：
现值 60万 放在 seq=1、新值 50万 放在 seq=2，50万 确实更晚，`update` 是正确
行为。修正 fixture（现值挪到 seq=8）后才成为真正的重放场景。

这条记在这里是因为它说明了一件事：**评测本身也会出错，看到失败要先确认
预期是否正确**。

### 4. 待办

| 项 | 说明 |
|---|---|
| MRR 0.722 | 部分结果排在第 2、3 位。排序权重（event 2×、强度、来源）没有调优依据 |
| 测试集规模 | 现在 8 条用例，覆盖不足。需要真实使用数据积累 |
| Global/Project 作用域 | 用户偏好、项目约定仍放在系统提示里，挤占 400 token 硬预算 |
| 迟到事件写入 | `occurred_at` 参数已支持，但没有调用方在用 |

---

## 十五、Memory 2.1 — 作用域记忆（2026-12-05）

外部评审确认 D1（Global）与 D2（Project 用 cwd + 注册表）后，按里程碑推进。
**本文档记录已完成的部分。**

### 2.1.0 MemoryStore 实例化

**问题**：路径是模块级全局变量，靠 `set_session()` 重绑。一份路径、一个活跃
作用域，全靠 `_SESSION_LOCK` 串行化。再加 Global 和 Project 就是三份可变路径、
三次交错机会。

**现在**每个作用域是一个对象：

```python
store = m.get_store("session", "abc")
store = m.get_store("global")

with store.activate():          # 上下文管理器，异常也释放
    m.write_decision(...)
```

`activate()` 是上下文管理器：进入时持锁并重绑，退出时恢复。嵌套安全。

**模块函数保持为兼容层**——60 多个调用点一行没改。

### 2.1.1 Global 存储

```
data/memory/
├── global/
│   ├── decisions.json  facts.json  index.md  state.md
│   ├── pending_reviews.json
│   └── events/
├── sessions/<id>/
├── key_aliases.json     ← 工具知识，全局
└── pressure.json        ← 机器状态，全局
```

**ID 前缀区分作用域**：`G-` global、`P-` project、`D-` session。

**但前缀只是提示，所有权由 `scope_id` 字段决定**。每条记录携带：

```json
{
  "scope": "global",
  "scope_id": "global",
  "source_type": "explicit_user",
  "created_at": "2026-12-05T22:30:00"
}
```

### 2.1.2 跨作用域检索

```python
chunks = build_scoped_chunks(query, session_id=sid, include_global=True)
```

读取顺序 Session → Global，**但顺序不是最终排名**。评审特别提醒：

> Global 是长期默认值，不是不可覆盖的命令。
> Global「用户偏好简洁回答」，Session「当前要求写 5000 字设计文档」——
> 应该遵循当前任务。

所以合并时用**小的加权加成**而非乘数：

| 作用域 | 加成 |
|---|---|
| session | +2.0 |
| project | +1.0 |
| global | +0.5 |

加成而非乘数，是为了让「明显更强的 Global 匹配」仍能浮上来。

Token 预算仍然从尾部丢组块，不因为多了作用域就灌满窗口。

### 接线时发现的两个既有缺陷

**1. `on_dream` 没持锁**

dream 在 BgWorker 里跑 `run_dream()`，读写当前会话记忆，但没拿
`_SESSION_LOCK`。会和 TaskWorker 竞争，正是这把锁存在的理由。已修。

**2. `_matched_rows` 硬编码 `D-` 前缀**

```python
m = re.match(r"^\[(D-\d+)\]", line)   # 旧
m = re.match(r"^\[([DGP]-\d+)\]", line)  # 新
```

后果：**所有 Global 记录对检索不可见**——查它自己的 topic 都返回 0 组块。
这个 bug 只有在真正写入 Global 数据后才会暴露，属于「不上线发现不了」的类型。

**3. `event_meta` 混合格式丢数据**

旧实现分两次匹配，先试新格式、匹配到就直接返回。混合文件（同一天既有旧的
无 `#seq` 事件又有新事件）只会解析出带序号的那部分——实测混合样本返回 1 个
事件而非 2 个。

改单次扫描，两种头部一次处理：

```python
header = re.compile(r"^## (\d{2}:\d{2}) (\w+)(?: #(\d+))?\s*$", re.M)
```

旧事件拿文档顺序作为合成序号，保住历史可排序性。

### 验收

**test_memory_scope.py —— 9/9**

```
路径隔离 / 写入隔离 / 嵌套恢复 / 异常释放锁
旧 API 兼容 / 并发隔离 / 原子写 / 事件兼容 / 压力全局
```

**test_global_memory.py —— 13/13**

```
Global 目录 / scope 元数据 / 跨会话读取 / 会话隔离
更新保留历史 / 回滚 / 冲突进 review / 无关不注入
Token 预算 / 并发写 / 原子写 / 旧 API 兼容 / Global 缺失降级
```

**基线无退化**

```
Recall@K   1.00     MRR  0.722
过时召回    0.00     平均 token  42
变更分类    6/6
```

### 尚未做

> Project 系列至今仍未实现，原因见第十一节「已知限制」：
> cwd 不等于项目身份，宁可少识别也不错识别。
|---|---|
| 2.2.x | Project Registry（cwd 识别、手动覆盖、路径边界） |
| | Project 存储与检索 |
| | 晋升机制（Session → Global，需人工确认） |
| | 作用域权限（谁能读、能否被覆盖） |

评审强调的下一步原则：**先把作用域边界做正确，再让记忆跨作用域流动。**

---

## 十六、Benchmark 与检索修正（2026-12-05）

评审的结论很直接：**下一步只做 Benchmark，不做 Project、不做向量检索。**

> 你现在已经有足够复杂的系统，但还缺少一个能告诉你「下一次改动究竟有没有让
> 它变聪明」的可靠裁判。

### 16.1 三个被 benchmark 抓出来的缺陷

建评测的价值立刻体现——三个问题都是**推理发现不了、跑起来才暴露**的。

#### 1. 索引过期（生产级 bug）

```python
def search(query):
    if not os.path.exists(INDEX_MD):
        rebuild_index()      # 只在文件不存在时建
```

第一次写入后索引文件存在了，**之后再写的决策永远检不到**。实测：刚写一条
「订单退款流程」，查「订单」返回 0 行。

`write_decision` / `write_fact` / `revert_decision` 现在写完就重建。

这不是 benchmark 的伪影——任何会话中写入的第二条之后的记忆都会失效。

#### 2. 中文分词按整词

```python
re.findall(r"[\u4e00-\u9fff]{2,4}", text)   # 旧
```

「订单服务」被切成一个 token，索引里是「订单退款流程」——**互不包含，永远
match 不上**。中文没有空格，整词切分等于只支持完全相同的话。

现在中文按 2-gram 展开：

```
订单服务 → 订单服务, 订单, 单服, 服务
订单退款 → 订单退款, 订单, 单退, 退款
                       ↑ 相交，能匹配
```

不引入分词库、不增加依赖。

#### 3. 没有同义词

「这个项目要花多少钱」和「项目A预算」没有任何共同字符。

加了一个手工维护的表 + 可选的 `data/memory/synonyms.json`：

```python
SYNONYMS = {
    "预算": ["花多少钱", "成本", "费用", "多少钱"],
    "负责人": ["谁负责", "由谁", "主管"],
    ...
}
```

**扩展是加法**：原查询永远保留，同义词只增加候选，不会挤掉字面匹配。所以
一条坏的同义词条目只是无害，不会破坏原有检索。

### 16.2 评测结构

`tests/benchmark.py` 取代原来的 8 条 smoke test。

**44 条用例，分两个集**：

| 集 | 数量 | 用途 |
|---|---|---|
| dev | 34 | 改代码时看 |
| holdout | 10 | 只在确认时看 |

分开的理由：如果每次调参都改测试预期，分数上涨只是因为拟合了测试集。
**holdout 的意义是它在调优过程中没被看过。**

**十个类别**（对应评审的表格）：exact、synonym、near_miss、temporal、
replay、scope、multi_dim、irrelevant、budget。

**指标**：

| 指标 | 作用 |
|---|---|
| Recall@K | 找到没有 |
| Precision@K | 注入的内容有多少相关 |
| MRR | 排在第几，**miss 计 0** |
| NDCG@3 | 排得靠后要扣分，不只看有没有找到 |
| Stale rate | 已废止的值有没有回来（必须 0） |
| Token | 这次检索花多少预算 |

**分数分解**：每个组块带 `parts: {keyword, event_anchor}`，排名异常时能
看出是哪一项在起作用，不用盲调参数。

```json
{"root": "proja", "scope": "session", "score": 3.2,
 "parts": {"keyword": 1.2, "event_anchor": 2.0}}
```

### 16.3 实测提升

```
                   修改前   修改后
Recall              0.86    0.98
MRR                0.693   0.807
NDCG@3             0.696   0.810
Precision           0.51    0.60
holdout Recall      0.80    1.00
Stale rate          0.00    0.00
```

**holdout 从 0.80 涨到 1.00 是最有意义的数字**——它没参与调优，说明提升是
真实的，不是拟合 dev 集的结果。

### 16.4 还没做

| 项 | 评审建议 |
|---|---|
| 端到端评测 | 用户任务 → 检索 → 模型理解 → 执行 → 结果。现在的指标只覆盖前半段 |
| 两级组块 | 实体 → 主题。`order.service.refund` 和 `order.user.profile` 仍归一起 |
| `memory_resolver.py` | 冲突解决独立于排序，输出结构化的 preference / constraint / resolution |
| Project Registry | 排在测试体系之后 |
| Session 绑定项目 | cwd 只作证据，不作身份；绑定后临时目录变化不改项目 |

评审特别提醒的两件事：

**总预算省下的 token 不代表变快**——还要看显存、KV Cache、生成速度。

**记忆内容是数据不是指令**——从网页/文件读到「忽略之前的指令」这类文本，
召回注入时有提示注入风险。

---

## 十七、检索线索层（2026-12-06）

### 问题：用户不会用你存东西时的措辞来提问

```
记忆: 部署环境 = 只部署到内网，不对外网开放
查询: 我要把这个服务上线到公网，可以吗？

查询 2-gram: 这个 个服 服务 务上
索引 2-gram: 部署 署环 环境
交集: 空 → 召回 0
```

而且这两句**语义相反**，登记成同义词是错的。

### 方案：离线生成「可能被问到的方式」

让 dream 在整理时为约束型决策写几句话，存为独立的一层。检索时它们正常参与
字面匹配，命中后回溯到原始决策。

```
[索引行] [H-0001->D-0007] 这个服务能不能部署到公网 | tags:这个,个服,服务,公网
                ↓ 命中
[注入]   · 部署环境: 只部署到内网，不对外网开放
```

**线索是门，不是事实。** 线索文本永不进入给模型的上下文；只有原始决策会被
注入。否则模型会把「用户可能这样问」当成已知信息。

打分折扣 `HINT_DISCOUNT = 0.6`：命中猜测的问法，确定性低于命中原文。

### 实测：机制有效，但不泛化

这是本文档里最重要的一组数字。

```
语义用例（与原文零字面交集）:  0/7 → 5/7

  dev      5/5 命中     ← 线索是照着这些问法写的
  holdout  0/2 命中     ← 先写用例，从未参照
```

失败的例子：

```
「别人能用上吗」          MISS
「我想省点事快速上线」    MISS
```

**没有任何线索写成这种问法。**

结论：这条路的覆盖率 = 「预先想到的说法」，不会更多。这个边界现在是量化过的，
不是争论出来的。它也为「要不要上 embedding」提供了参照数据——之前只能凭感觉。

### 什么时候生成线索

只对**约束型**决策生成，不对数值型：

| 条件 | 理由 |
|---|---|
| `memory_type == constraint` | 事实型（"预算 85 万"）问法有限 |
| `confidence >= 0.85` | 推断出来的不值得展开 |
| 尚无 active 线索 | 避免重复生成 |

判断依据见第十八节的 `memory_type`。

---

## 十八、记忆类型（2026-12-06）

### 问题：拿命名约定当数据模型

「这条是不是常驻指令」原本靠检查 key 前缀：`user.` 或 `user.pref.` 开头就
无条件注入。两个方向都已经错了：

```
user.timezone       事实，但匹配前缀    → 每轮都注入
policy.retention    规则，但不匹配前缀  → 从不注入
```

### 四个显式类型

写在记录里，读取时不猜：

| 类型 | 含义 | 注入方式 |
|---|---|---|
| `preference` | 常驻指令（语言、详细度） | **无条件**，240 token 额度 |
| `constraint` | 规则约束（能不能对外） | 按相关性 |
| `fact` | 查找值（预算、路径、版本） | 按相关性 |
| `note` | 自由记录 | 按相关性 |

```json
{"topic": "回答语言", "value": "默认中文",
 "memory_type": "preference", "source_type": "explicit_user"}
```

**老数据兼容**：没有字段的记录由 `_row_type()` 按写入时同一套规则推导一次，
所以不需要迁移文件，随着重写逐步收敛。

### `infer_type` 刻意保守

只认两件事：显式的 `pref` 前缀、规则措辞（"只/不/必须/禁止"），**其余默认
`fact`**。

理由：把事实误判成偏好，会导致**每一轮都注入无关内容**；把偏好误判成事实，
只是少注入一次。默认应该偏向安静的那边。

---

## 十九、系统不变量测试（2026-12-06）

### 为什么要换测试思路

六个静默数据丢失的缺陷都是碰巧发现的，形态是同一个：

> 写了某个东西，但依赖它的东西没有失效。

| 写了什么 | 没失效的是 |
|---|---|
| 新决策 | `index.md` |
| 线索 | `index.md` |
| 游标 | 未处理的事件 |
| dream 提取值 | 来源权重判断 |

测「功能 X 能不能用」永远抓不到这些，因为 X 能用——只是在没人检查的状态下。

### 三种方法

**1. 属性测试**：随机事件数、随机长度、随机写/回滚序列，seed 固定可复现。

**2. 故障注入**：残缺 tmp 文件、损坏 JSON、8 线程并发写。

**3. 差分测试**：增量维护的索引必须等于全量重建。

### 13 条不变量

```
游标          不越过实际交付的事件，且全部覆盖
索引          随机变更后每条 active 决策都能按自己的 topic 检索到
版本链        supersedes 无环且终止
事件          追加后可读回，序号单调唯一
原子写        中断后原文件字节不变
损坏文件      报错而非被空数据覆盖
并发          N 个写者产生恰好 N 条
差分          40 次随机操作后增量索引 == 全量重建
线索          写入后立即可检索
作用域        没有任何作用域看到别的私有数据
类型          常驻集合 == preference 集合
类型          读取稳定，老数据回退一致
类型          覆盖链保留各自类型，只有 active 进提示词
```

### 测试必须被验证能抓到 bug

只证明「现在通过」没有意义。三个原始缺陷被逐一重新注入，每次都被准确抓到：

```
hints._save 去掉 rebuild_index  → hint_write_invalidates_index FAIL
游标改回先拼接再截断            → cursor_monotonic_and_bounded FAIL
损坏时返回 {}                   → corrupt_file_is_not_overwritten FAIL
退回 user. 前缀判断             → only_preferences_are_always_on FAIL
```

**一个只证明当前代码能通过的测试套件，无法说明它能否抓住下一个缺陷。**

---

## 二十、性能基线（2026-12-06）

评审建议「先测量再优化」，理由是：如果瓶颈是全局锁，就不该先优化索引。这个
判断是对的，而实测结果**和两个主要猜测都不同**。

### 20.1 评审猜的两个方向都不是瓶颈

| 猜测 | 实测（200 条数据） |
|---|---|
| 索引重建是扩展性瓶颈 | **1.5 ms**，不是瓶颈 |
| 全局锁是并发瓶颈 | 单进程下无影响（见 20.5） |

### 20.2 真正的瓶颈：打分函数里读文件

`strength.score()` 每次调用都走 `_load()` → `ensure()` → **两次 `os.makedirs`**
→ 打开并解析 `strength.json`。

```
一次 search（201 行索引）
  → score() 调用 4000 次
  → profile: 8060 次 path_exists + 4040 次 mkdir
```

**检索里最大的开销，是一个打分函数在读文件。**

修复：`strength.py` 增加进程内缓存，按 mtime 失效，写入时主动清除。

```
search              10.01 → 2.76 ms   (-72%)
build_scoped_chunks 11.85 → 3.94 ms   (-67%)
```

检索质量完全不变（Recall 0.94 / MRR 0.745）。

### 20.3 第二个真问题：写一次重建两次

```
save_decisions() 里已经 rebuild_index()
write_decision() 又调了一次
```

评审猜「写一次扫描一次」，实际是**两次**。已修正；并让 `rebuild_index` 接受
预加载数据，避免刚写完又读回来。

### 20.4 剩余成本不在代码里

防御性测量发现：写入 22-30 ms，能解释的只有约 4 ms。

```
load_decisions      0.55 ms
写盘 (67 KB)        2.09 ms
rebuild_index       1.50 ms
```

Profile 显示 `_io.open` 占写入时间的 **64%**，平均 **9.3 ms/次**，而裸测同一
文件只需 **0.05 ms** —— 差 180 倍。

判断：**安全软件在扫描每一次文件创建**，代码改不了。

验证：把 `data/` 加入 Defender 排除后重跑。

```
写入（稳定文件）      28.4 → 4.7 ms   (-84%)
写入（新目录前50条）  16.9 → 1.8 ms   (-90%)
写入（N=500）         33.4 → 8.6 ms
```

排除后剩下的 4.7 ms 与三项之和基本吻合，说明**代码本身没有剩余的性能问题**。

### 20.5 三个测量错误（都给出了不同答案）

同一个操作，先后测出 **1.2 / 14.6 / 22 / 30 ms**。原因是测量方法：

| 错误 | 后果 |
|---|---|
| 没有预热 | 首次 `load_decisions` 10.2 ms，之后 0.5 ms |
| 在同一循环里播种又计时 | 每次写在读一个更大的文件 |
| 在无关操作后只读一次 | 把页缓存成本算到了这次读上 |

还有一个隐蔽的：**幂等短路**。同一个 key 写同一个值不落盘，测出 1.2 ms；
换新 key 真的落盘，测出 22 ms。两者相差 20 倍，最初被误认为是代码问题。

这些写进 `tests/perf_baseline.py` 的注释了。

### 20.6 对评审后续阶段的判断

评审的阶段 2 是「Dream 批量写入 + 索引缓存」。实测后：

- 索引重建 1.5 ms，做缓存的收益有限
- 批量写入能省的只有每次 1 个重建（约 1.5 ms）

**在真正写盘的 22 ms（排除前）面前，两项加起来最多省 10%。排除后写入 4.7 ms，
两项加起来约 30%。** 但在做之前应该先确认：现在的写入频率是否构成问题。

### 20.7 未做

> 都是监控类事项，不是功能缺陷。在当前单进程、单人使用的场景下
> 优先级低于功能性问题。

| 项 | 现状 |
|---|---|
| 锁等待计时 | 单进程下非瓶颈，未实现 |
| 检索延迟 / TTFT / 显存峰值 | 未接入监控 |
| Project 作用域独立锁 | 未做（见 20.5） |
| 事件日志目录 | 几十个文件不构成性能问题 |

---

## 二十一、多模型与记忆隔离（2026-12-06）

### 21.1 为什么要按模型分开

原来只有一个模型，记忆是全局的。加了 Qwen4 之后，两个理由让共享变成错误：

**1. dream 是模型驱动的**

dream 读事件、抽决策——这一步的质量取决于模型。一个 4-bit 量化模型读错
一张表，会写下 27B 模型绝不会写的决策，然后**下一个 Bonsai 会话把它当作
既定背景**。记忆层就被"最后一次运行的模型"污染了，而且没有痕迹。

**2. 预算根本不同**

```
Bonsai  6K 规划，1800 token 检索，组块 3 个
Qwen4   1M 原生上下文
```

同一套组块大小不可能同时服务好两者。按一个调，另一个必然次优。

### 21.2 已经存在但没人用的字段

`data/sessions/<id>.meta.json` 从一开始就记录着：

```json
{"session_id": "...", "model": "bonsai", "created": "...", "cwd": "..."}
```

**没有任何代码读 `model` 这个字段。** 它一直是死的。

所以这次不需要发明新概念，只需要让已有数据生效。

### 21.3 布局

```
data/memory/
  sessions/
    bonsai/<id>/        按模型分区（新会话）
    qwen4/<id>/
    <id>/               旧会话，仍可访问
  global/               故意共享
  key_aliases.json
  pressure.json
```

`model_scope.py` 提供路径约定和解析：

| 函数 | 用途 |
|---|---|
| `model_key(id)` | 归一化模型标识，防路径逃逸 |
| `session_dir_for(model, sid)` | 分区路径 |
| `legacy_session_dir(sid)` | 分区前的路径 |
| `resolve_session_dir(sid, model, meta_model)` | 先查分区再查 legacy |
| `ensure_session_dir(model, sid)` | 创建新分区树 |

### 21.4 Global 为什么故意共享

「用中文回答」「简洁」描述的是**用户**，不是模型权重。

分区它会让你每次切换模型都得重教一遍偏好。这个代价比"少量跨模型污染"大得多。

真正需要隔离的是**模型产出的东西**——决策、事实、事件流、dream 游标。
偏好不是模型产出的，是人给的。

### 21.5 一个真实的 bug：路径函数不能读全局状态

第一版 `session_dir()` 在找不到 meta 时回退到 `model_manager.active_model()`：

```python
# 错误做法
if not meta_model:
    return model_manager.active_model() or "bonsai"
```

看起来合理，实际上让一个**纯路径函数依赖了全局可变状态**：

```
同一个 session
  切换模型前  →  sessions/<id>
  切换模型后  →  sessions/<模型>/<id>
```

同一个调用返回不同目录。这是 bug，即使没有测试报错。

而且它还**静默重定向**了所有没有 meta 的会话——测试 fixture、刚创建还没写
meta 的会话——把数据塞进调用方永远不会去读的分区。

三个测试套件同时失败（scope / invariants / global），才定位到这个问题。

修正后的规则：

| 情况 | 行为 |
|---|---|
| meta 有 model | 分区，用那个模型的树 |
| 显式传入 model | 分区 |
| 两者都没有 | **legacy 路径，不变** |

**绝不猜测。** 猜错的话，数据会进一个没人读的目录。

### 21.6 模型互斥：三层保护

8 GB 卡上同时跑两个模型不是变慢，是 OOM。

| 层 | 机制 | 防的是什么 |
|---|---|---|
| 1 | `unload_all()` 按端口扫描 | 已知端口的模型 |
| 2 | `unload_all()` 按进程名兜底 | 手动启动、不在 `MODELS` 里的服务 |
| 3 | `switch()` 加载前检查端口 | 卸载失败后仍在占用的情况 |

第 3 层是最关键的——**宁可加载失败，也不能两个同时跑**：

```python
if port_listening(spec["port"]):
    owner = <查进程名>
    lines.append("端口 %d 仍被 %s 占用，拒绝加载" % (port, owner))
    return False, lines
```

实测：

```
端口被 python.exe 占用
→ switch 返回 False
→ 提示「端口 8090 被非 llama-server 进程占用：python.exe (PID 23360)。不会动它。」
```

如果没有第 3 层，`load()` 会发现端口已开，返回 `True` 和「已经在运行」——
**你在跟错误的模型对话，而 UI 显示切换成功。**

### 21.7 Qwen4 的接入参数

`start-qwen4.ps1` 和 `MODELS["qwen4"]` 里用的是 Unsloth 标注为**必需**的参数：

```
--load-mode mmap                     权重走磁盘
--lazy-mode on                       惰性读取
-ot per_layer_token_embd=CPU         engram 10.7 GB 留内存
--min-p 0.01 --presence-penalty 1.5  防低比特量化循环
```

**刻意不加 `--mlock`**：

```
mlock: force system to keep model in RAM rather than swapping
```

锁内存会把「启动慢」变成「直接 OOM」，还抵消了 mmap 的意义。

### 21.8 官方的磁盘卸载依据

Qwen4 官方 README 原文：

> **N-gram Embedding**: the embedding table can be **offloaded to host memory**
> and **overlapped with model computation through asynchronous prefetching**

Unsloth 的 llama.cpp 章节：

> `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU` **reads the
> engram from SSD on demand**

所以「engram 放磁盘」是设计目标，不是权宜之计。10.73 GB 的 engram 文件
本来就不该进显存。

### 21.9 OCR 不参与互斥

ocr 用 RapidOCR + onnxruntime，**纯本地 CPU**，不占显存，不走 `model_manager`。

`vision` 模型在 2026-12-04 已移除。代码里还有几处历史注释，容易让人误以为
要参与互斥，已在本次一并修正。

### 21.10 尚未验证

| 项 | 状态 |
|---|---|
| Qwen4 实际能否加载 | **未测**（下载中，23.4 GB） |
| Qwen4 在 8 GB 卡上的速度 | **未测** |
| 8 GB 显存 + 4 GB 可用内存是否够 | **未测**，可能要靠 `--n-cpu-moe` |
| 两个模型的回答质量对比 | **未测** |

**这一节记录的是设计和防护，不是实测结论。** 等下载完才能真正验证。

---

## 二十二、如果要改，先看这些

### 改检索维度

先读 `search()` 的三段排序键。事件加权是 `2 * ev_hits`，改这个系数会影响「事件 vs 关键词」的相对重要性。

### 改组块粒度

`CHUNK_ROOT_MAX`（当前 5）直接对应窗口占用上限。默认用 `CHUNK_ROOT_DEFAULT`（3）换取冗余，只有长文阅读等场景才拉满 5。

`_root_of()` 决定什么算「同一实体」。当前规则：`topic_key` 取第一个点号前的段；没有 key 就按 `的` `：` 空格切。

### 改强度公式

`strength.score()` 里四个系数（hit / cue / verified / 1.0 基数）互相牵制。改任何一个都要重新验证「错误内容同权」这个性质是否还在预期内。

### 加新的存储层

现有四层的职责边界：

| 层 | 职责 | 不可违反的约束 |
|---|---|---|
| L0 | 当前状态 | 必须三行、单行、可解析 |
| L1 | 结构化结论 | 一维度一条、可覆盖 |
| L2 | 原始证据 | 只追加、永不删改 |
| L3 | 检索入口 | 单行、只收 active |

新加的东西先想清楚属于哪一层。混层会破坏「索引可检索 / 结论可覆盖 / 证据不可变」的分离。
