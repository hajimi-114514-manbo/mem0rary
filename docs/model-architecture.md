# 模型架构对比与推测解码实测

> 2026-12-06
> 数据来源：直接读 GGUF 头元数据，不是引用二手资料

---

## 一、两个模型的身份

| | Bonsai | Qwen4 |
|---|---|---|
| 文件名 | `Ternary-Bonsai-2.5-27B-PTQ1_0.gguf` | `Qwen4-35B-A3B-UD-IQ2_XXS-*.gguf` |
| **`general.architecture`** | **`qwen35`** | **`qwen4exp`** |
| `general.name` | Ternary-Bonsai-2.5-27B | Qwen4-35B-A3B |
| `general.size_label` | 27B | 256x23B |
| 元数据键前缀 | `general` / `prism` / `qwen35` | `general` / `quantize` / `qwen4exp` / `split` |
| 量化来源 | PrismML（`prism.hadamard`） | Unsloth |

**两个架构标识符不同，不是同一个东西的不同叫法。**

---

## 二、参数对比

### 2.1 结构

| 参数 | Bonsai | Qwen4 |
|---|---|---|
| `block_count` | 64 | 41 |
| `embedding_length` | 5120 | 2048 |
| `attention.head_count` | 24 | 16 |
| `attention.head_count_kv` | **4** | **2** |
| `attention.key_length` | 256 | 256 |
| `attention.value_length` | — | 256 |
| `full_attention_interval` | **4** | **4** |
| `feed_forward_length` | **17408（稠密）** | 512（专家） |
| `expert_count` | **无** | 256 |
| `expert_used_count` | **无** | 8 |
| `context_length` | 262144 | 1048576 |

### 2.2 位置编码（完全一致）

```
qwen35.rope.freq_base           1e7        qwen4exp.rope.freq_base          1e7
qwen35.rope.dimension_count     64         qwen4exp.rope.dimension_count    64
qwen35.rope.dimension_sections  [11,11,10,0]  同  [11,11,10,0]
```

### 2.3 状态空间（完全一致）

```
qwen35.ssm.conv_kernel     4       qwen4exp.ssm.conv_kernel     4
qwen35.ssm.group_count    16       qwen4exp.ssm.group_count    16
qwen35.ssm.inner_size   6144       —（Qwen4 未暴露）
qwen35.ssm.state_size    128       —（Qwen4 未暴露）
qwen35.ssm.time_step_rank 48       —
```

### 2.4 Qwen4 独有

| 参数 | 值 | 含义 |
|---|---|---|
| `qwen4exp.attention.compress_ratios` | `[0,0,0,4,...]` | 每 4 层压缩比 4:1 |
| `qwen4exp.attention.recurrent_layers` | `[T,T,T,F,...]` | 每 4 层 1 个全注意力 |
| `qwen4exp.attention.indexer.head_count` | 4 | QSA 压缩索引器 |
| `qwen4exp.attention.indexer.key_length` | 128 | |
| `qwen4exp.attention.indexer.top_k` | 2048 | 压缩后保留的块数 |
| `qwen4exp.ple.*` | 见下 | PLE / engram |
| `qwen4exp.hyper_connection.count` | 4 | 残差流 4 支 |
| `qwen4exp.hyper_connection.low_rank` | 256 | |
| `qwen4exp.nextn_predict_layers` | 1 | MTP |

### 2.5 Bonsai 独有：`prism.*`

```
prism.hadamard.transform      normalized-sylvester-walsh-hadamard
prism.hadamard.axis           input-last-dimension
prism.hadamard.block_size     1024
prism.hadamard.gdn_v_grouped  True
prism.hadamard.inverse_weight_names  ['token_embd.weight']
prism.hadamard.sign_widths    [5120, 6144, 17408]
prism.hadamard.weight_names   401 项
```

**这是三元量化的实现方式**：用 Hadamard 变换把权重旋转到「符号分布更适合 1.58-bit」的基上。
`file_type = 143`，`PTQ1_0 - 1.75 bpw ternary`。

---

## 三、Qwen4 的 PLE（10.7 GB 那张表）

```
ple.ngram_size            3          三元组查表
ple.heads_per_ngram       8          每 n-gram 8 个头
ple.layers                [1]        只作用于第 1 层
ple.conv_kernel           4
ple.head_vocab_sizes      [10000019, 10000079, 10000103, ...]   8 个千万级
ple.head_offsets          [0, 10000019, 20000098, ...]
```

**8 个词表，每个约 1000 万项**，合计 10.73 GB —— 这就是 engram 文件的全部内容。

官方 README 的说法：

> Combined with n-gram embeddings, the architecture **improves model quality
> without extra compute or accelerator memory overhead**

`ple.layers = [1]` 说明它只注入第 1 层，不是每层都加。

---

## 四、架构上的一个纠正

**我一开始断言：「Bonsai 的 `qwen35` 是 Qwen4 的直系前身」——这个说法没有依据。**

推断过程是：看到 `rope.dimension_sections`、`freq_base`、`ssm.conv_kernel`、
`ssm.group_count` 四项完全一致，就认为同源。

**问题在于：这些是 Qwen3.5 以来整个家族的共性参数，不能证明血缘关系。**

准确的说法：

```
Bonsai 架构标识 = qwen35（Qwen 3.5 世代）
Qwen4 架构标识 = qwen4exp
两者共享 GDN + 周期性全注意力的设计，这是家族特征
但"直系前身"是推测，没有证据
```

另外关于命名：官方说 Qwen4 建立在 **Qwen3.8-Flash-Next** 上，而后者基于 **Qwen3.5**。
如果 Bonsai 真是 Qwen3.8 派生，`architecture` 应该标成 `qwen38` 之类，而不是 `qwen35`。

**观察相似性不等于断言渊源。** 相同超参数 + 不同架构名 = 同族，不是直系。

---

## 五、KV cache 的实际代价

只有 `full_attention_interval` 命中的层需要 KV cache：

| 模型 | 层数 | 全注意力层 | 计算式 |
|---|---|---|---|
| Bonsai | 64 | **16** | `2 × 16 × 4头 × 256维 × ctx × bytes` |
| Qwen4 | 41 | **10** | `2 × 10 × 2头 × 256维 × ctx × bytes` |

### 实测

| 模型 | ctx | 理论 KV (f16) | 实际显存净增 |
|---|---|---|---|
| Bonsai | 8192 | 0.57 GB | **6,457-6,561 MiB** |
| Bonsai | 32768 | 2.28 GB | **7,131 MiB** |

**关键发现：KV cache 不是瓶颈，权重才是。**

Bonsai 27B 三元量化后权重占 5.57 GiB，加上计算缓冲约 6.5 GB。
8 GB 卡上，32K 上下文把显存推到 121 MiB 剩余，**生成直接卡死**。

结论：

```
Bonsai 可用上限是 8192，不是原生 262144
32K 能加载成功，但一请求就 OOM
```

---

## 六、n-gram 推测解码实测

### 6.1 背景

Qwen4 的 PLE 是**训练出来的权重表**，无法复制给 Bonsai。
但 `llama.cpp` 有**运行时**的等价机制：n-gram 推测解码。

```
PLE（模型内）      查出「接下来最可能是什么」→ 直接产出
n-gram 推测（运行时）在上下文里找重复片段 → 先猜几个 token → 并行验证
```

### 6.2 可用性

`llama-prism`（Bonsai 用的构建）支持：

```
--spec-type none,draft-simple,draft-eagle3,draft-mtp,draft-dflash,
            draft-dspark,ngram-simple,ngram-map-k,ngram-map-k4v,
            ngram-mod,ngram-cache
```

### 6.3 实测数据

固定条件：ctx=8192，`-ctk q4_0 -ctv q4_0`，`reasoning_effort=medium`。

| 配置 | 短问答 | 重复输出 |
|---|---|---|
| 无 spec | **31.6 tok/s** | — |
| `ngram-simple -n 12 -m 48` | 29.3 | — |
| `ngram-mod -match 24 -min 48 -max 64` | 27.2 | **44.4 tok/s** |

**重复输出测试**：要求把同一句话输出十遍，`ngram-mod` 达到 44.4 tok/s，
比基线快约 40%。

### 6.4 判断

**暂不开启。** 理由：

1. 普通问答**慢 14%**（27.2 vs 31.6），这是确定成本
2. 受益场景是**输出重复**，不是输入重复
3. 记忆注入（`[MEM]` / `[PREFS]`）是**输入侧**，推测主要加速输出

**例外**：经常让模型复述、做格式转换、总结长文档时，收益明显。

---

## 七、Bonsai 的最终配置

```python
"bonsai": {
    "ctx": 8192,                  # 32K 实测 OOM
    "extra": ["-ctk", "q4_0", "-ctv", "q4_0"],   # cache 从 f16 的 0.57 → 0.16 GB
}
```

| 指标 | 值 |
|---|---|
| 显存净增 | 6,457 MiB |
| 剩余显存 | 1,186 MiB |
| 短问答 | 30.5 tok/s |
| 7217 token 输入 | 9.8s，正常 |

**没有加 `-cmoe`**：Bonsai 是稠密模型（`feed_forward_length = 17408`，无 `expert_count`），
MoE 相关参数对它无效。Qwen4 的配置不能照搬。

---

## 八、方法说明

所有架构数据都是**直接解析 GGUF 头**得到的，不是引用文档或推测。

解析时的两个坑：

1. **值类型 `6` 是 float32**。漏掉它会 `KeyError` 中断读取。
2. **大数组要跳过而不是读入**。`ple.head_vocab_sizes` 有 8 项没问题，但
   `tokenizer.ggml.tokens` 有 248320 项，读入会耗掉几秒和几十 MB。
