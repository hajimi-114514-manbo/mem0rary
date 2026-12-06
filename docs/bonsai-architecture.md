# Bonsai 27B 架构与配件说明

> 2026-12-06
> 数据来源：直接解析 GGUF 头（851 个张量、48 项元数据），非引用文档

---

## 一、身份

```
文件      Ternary-Bonsai-2.5-27B-PTQ1_0.gguf
大小      5,993,834,848 字节 = 5.58 GiB
GGUF      版本 3
架构      qwen35
名称      Ternary-Bonsai-2.5-27B
参数规模  27B（元数据 size_label）
量化      file_type = 143 = PTQ1_0，1.75 bpw ternary
张量      851 个
元数据    48 项
```

**型号拆解：**

| 段 | 含义 |
|---|---|
| **Ternary** | 三值权重（-1 / 0 / +1） |
| **Bonsai** | PrismML 的模型系列 |
| **2.5** | 系列版本（官方称 Bonsai 2） |
| **27B** | 参数规模 |
| **PTQ1_0** | 打包格式，1.75 bit/权重 |

### PTQ1_0 vs PQ2_0

官方提供两种打包：

| 格式 | 大小 | 说明 |
|---|---|---|
| **PTQ1_0** | 5.95 GB | 1-bit slot 存三值，当前使用 |
| PQ2_0 | 7.21 GB | 2-bit slot 存三值，**解包成本更低** |

**注意**：同目录下没有 `Qwen3.8` 命名，元数据架构是 `qwen35`。如果它是 Qwen3.8
派生，架构标识应该是 `qwen38` 之类。

---

## 二、核心参数

### 2.1 规模

| 参数 | 值 |
|---|---|
| `block_count` | **64** |
| `embedding_length` | 5120 |
| `feed_forward_length` | 17408 |
| `context_length` | **262144**（原生） |

### 2.2 注意力

| 参数 | 值 |
|---|---|
| `attention.head_count` | 24 |
| `attention.head_count_kv` | **4** |
| `attention.key_length` | 256 |
| `attention.value_length` | 256 |
| `attention.layer_norm_rms_epsilon` | 1e-6 |
| **`full_attention_interval`** | **4** |

`full_attention_interval = 4` 是关键：**每 4 层一个全注意力，其余是 GDN**。

### 2.3 状态空间（Gated DeltaNet）

| 参数 | 值 |
|---|---|
| `ssm.conv_kernel` | 4 |
| `ssm.group_count` | 16 |
| `ssm.inner_size` | 6144 |
| `ssm.state_size` | 128 |
| `ssm.time_step_rank` | 48 |

### 2.4 位置编码

| 参数 | 值 |
|---|---|
| `rope.freq_base` | **10,000,000**（常规模型约 1e4-1e5） |
| `rope.dimension_count` | 64 |
| `rope.dimension_sections` | **[11, 11, 10, 0]** |

`freq_base` 是 1e7，支撑 262144 的外推。`dimension_sections` 四段里最后一段为 0，
暗示多模态分段。

### 2.5 采样默认值

```
general.sampling.temp   1.0
general.sampling.top_k  20
general.sampling.top_p  0.95
general.sampling.min_p  0.05      ← 注意，Qwen4 没有这一项
```

---

## 三、层结构：64 层 = 48 GDN + 16 全注意力

这个分配不是猜的，是从张量名单里数出来的。

### 3.1 两类层的张量差异

| | GDN 层（48 个） | 全注意力层（16 个） |
|---|---|---|
| 张量数 | **14** | **11** |
| 注意力 | `attn_qkv` + `attn_gate` | `attn_q` / `attn_k` / `attn_v` / `attn_output` |
| 归一化 | `attn_norm` / `post_attention_norm` | `attn_q_norm` / `attn_k_norm` |
| 状态 | `ssm_a` / `ssm_alpha` / `ssm_beta` / `ssm_conv1d` / `ssm_norm` / `ssm_out` | 无 |

**实例对比：**

```
blk.0（GDN）                blk.3（全注意力）
  attn_gate.weight            attn_k.weight
  attn_norm.weight            attn_k_norm.weight
  attn_qkv.weight             attn_norm.weight
  ffn_down.weight             attn_output.weight
  ffn_gate.weight             attn_q.weight
  ffn_up.weight               attn_q_norm.weight
  post_attention_norm.weight  attn_v.weight
  ssm_a                       ffn_down.weight
  ...（共 14 个）              ...（共 11 个）
```

### 3.2 分配规则

`full_attention_interval = 4`，每 4 层出现一个全注意力：

```
blk.0   GDN
blk.1   GDN
blk.2   GDN
blk.3   全注意力   ← 每 4 层
blk.4   GDN
...
blk.63  全注意力
```

**48 个 GDN + 16 个全注意力 = 64。**

### 3.3 张量数量验证

```
attn_qkv        48 个   → 每个 GDN 层一个
attn_q           16 个   → 每个全注意力层一个
attn_k           16
attn_v           16
ssm_out          48
ssm_alpha        48
```

数字对得上。

---

## 四、参数分布

按张量名分类统计（总计约 268.8 亿参数）：

| 类别 | 张量数 | 参数量 | 占比 |
|---|---|---|---|
| `ffn_down` | 64 | 5,704,253,440 | 21.21% |
| `ffn_gate` | 64 | 5,704,253,440 | 21.21% |
| `ffn_up` | 64 | 5,704,253,440 | 21.21% |
| `attn_qkv` | 48 | 2,516,582,400 | 9.36% |
| `attn_gate` | 48 | 1,509,949,440 | 5.61% |
| `ssm_out` | 48 | 1,509,949,440 | 5.61% |
| `output.weight` | 1 | 1,271,398,400 | 4.73% |
| `token_embd.weight` | 1 | 1,271,398,400 | 4.73% |
| `attn_q` | 16 | 1,006,632,960 | 3.74% |
| `attn_output` | 16 | 503,316,480 | 1.87% |
| `attn_k` / `attn_v` | 各 16 | 各 83,886,080 | 各 0.31% |
| `ssm_alpha` / `ssm_beta` | 各 48 | 各 11,796,480 | 各 0.04% |
| `ssm_conv1d` | 48 | 1,966,080 | 0.01% |
| 各种 norm | 241 | 约 67 万 | 约 0% |

**FFN 占 63.6%**，是参数主体。这是稠密模型的特征——没有 MoE 专家可以稀疏激活。

### 4.1 量化分布

```
PTQ1_0（三值）    402 个张量    ← 权重主体
F32（全精度）     449 个张量    ← norm 层和 ssm 小参数
```

**norm 层保持 F32 是标准做法**，归一化对精度敏感。

---

## 五、配件一：PrismML Hadamard 变换

这是三值量化的核心技术，Bonsai 独有（Qwen4 没有）。

```
prism.hadamard.transform       normalized-sylvester-walsh-hadamard
prism.hadamard.axis            input-last-dimension
prism.hadamard.block_size      1024
prism.hadamard.version         1
prism.hadamard.gdn_v_grouped   True
prism.hadamard.sign_mode       explicit
prism.hadamard.sign_values     <数组 28672 项>
prism.hadamard.sign_widths     [5120, 6144, 17408]
prism.hadamard.weight_names    <数组 401 项>
prism.hadamard.inverse_weight_names  ['token_embd.weight']
```

### 5.1 作用

三值量化的难点：把连续权重压到 {-1, 0, +1} 会损失大量信息。

**Hadamard 变换**把权重旋转到一个基上，使数值分布更适合三值化——具体说，让
每个块的数值尽量集中、离群值减少，这样三值表示能保留更多信息。

`normalized-sylvester-walsh-hadamard` 是具体的变换类型：
- **Sylvester**：递归构造的 Hadamard 矩阵
- **Walsh**：只用 +1/-1 的正交基
- **normalized**：带归一化系数，保持向量长度

### 5.2 三个宽度

```
sign_widths = [5120, 6144, 17408]
```

对应模型里的三种张量宽度：

| 宽度 | 对应 |
|---|---|
| 5120 | `embedding_length`，注意力投影 |
| 6144 | `ssm.inner_size` |
| 17408 | `feed_forward_length` |

**每个宽度需要自己的一组符号，所以 `sign_values` 有 28672 项**（三个宽度之和的
一部分，F32 存储的符号模式）。

### 5.3 `inverse_weight_names`

```python
['token_embd.weight']
```

**嵌入层需要反向变换**。因为它是查表（不是矩阵乘），变换方向与其他层相反。

### 5.4 为什么必须用 PrismML 的 llama.cpp

普通 llama.cpp 不认识 `prism.hadamard.*` 元数据，也不知道 `file_type = 143`
（PTQ1_0）。加载会失败：

```
llama_model_loader: failed to load model
```

**这就是为什么 `llama-prism` 和 `llama-new` 必须分开**——前者支持 PTQ1_0，
后者支持 Qwen4 的分词器，两者都不全能。

---

## 六、配件二：聊天模板

```
tokenizer.chat_template   8,952 字符
tokenizer.ggml.model      gpt2
tokenizer.ggml.pre        qwen35
tokenizer.ggml.bos_token_id      248044
tokenizer.ggml.eos_token_id      248046
tokenizer.ggml.padding_token_id  248044
tokenizer.ggml.add_bos_token     False
词表大小                  248,320
```

### 6.1 模板里有什么

```
✅ vision_start / vision_end 标记
✅ reasoning（thinking）支持
✅ 工具调用
✅ image / video 输入分支
```

**但模型里没有任何视觉张量，也没有 mmproj 文件。**

```
视觉张量: 0 个
同目录 mmproj: 无
```

**结论：模板支持视觉，但这个模型文件不包含视觉编码器。** 需要单独的
`mmproj-*.gguf` 才能处理图片。你现在只能用纯文本。

### 6.2 reasoning 参数

模板支持 `reasoning_effort`，合法值是 **`low` / `medium` / `high` / `xhigh`**。

注意与 Qwen4 的区别：

| | Bonsai | Qwen4 |
|---|---|---|
| 合法值 | low / **medium** / high / xhigh | off / low / high / xhigh |
| `medium` | ✅ 支持 | ❌ **不支持** |
| `off` | ❌ **不支持** | ✅ 支持 |
| `enable_thinking` | ✅ 支持 | ⚠️ 与 effort 冲突时 500 |

**这是我踩过的坑**：把 Qwen4 的 `reasoning_effort: "off"` 发给 Bonsai 会 500。

---

## 七、配件三：循环适配器（未启用）

### 7.1 是什么

在冻结的 base 模型上，让中间层重复执行。**不改动原始权重**。

### 7.2 现成的件

| 仓库 | 内容 | 大小 |
|---|---|---|
| `sliderforthewin/Looped-Qwen3.8-27B` | 适配器权重 + 训练，MIT | — |
| **`iamkrazee/Looped-Bonsai2.5-27b-sidecar`** | **GGUF 转换版** | **168.88 MB** |
| `junafinity/Ternary-Bonsai-2.5-27B-Uncensored-Looped-vllm` | 烘焙好的完整模型（vLLM） | — |

sidecar 的模型卡明确：

> Quant-agnostic — works zero-shot with `Ternary-Bonsai-2.5-27B`
> (`PTQ1_0`, `PQ2_0`, etc.)
> Recommended passes: `--loop-passes 2`

### 7.3 为什么现在用不了

```
需求      --loop-sidecar 参数
上游 PR   PrismML-Eng/llama.cpp#509
状态      open，未合并（2026-12-03 创建）
改动      +1314 -86，21 个文件
```

**预编译产物调查：**

| 来源 | 结果 |
|---|---|
| fork 的 GitHub Release | 无 |
| fork 的 CI artifact | 0 个 |
| 第三方预编译 | 未找到 |

fork 分支本身存在（`iamkrazee/llama.cpp` 的 `feat/looped-qwen35`，
commit `654973fe`），但**只能自己编译**。

本机缺：

```
cmake              ❌
VS Build Tools     ❌
CUDA 开发包         ⚠️ 只有运行时
```

**预计 6-8 GB 下载 + 1.5-3 小时。**

### 7.4 两个未解问题

**1. 需要 `-mtp` 版的 base 模型**

模型卡的用法示例：

```bash
llama-server \
  -m Ternary-Bonsai-2.5-27B-PTQ1_0-mtp.gguf \
  --loop-sidecar Looped-Bonsai2.5-27b-sidecar.gguf \
  --loop-passes 2 \
  --spec-type draft-mtp
```

注意 `-mtp` 后缀。**本模型元数据里没有 `nextn_predict_layers` 字段**，即没有
MTP 层。不带 MTP 能否用循环适配器，模型卡没说。

**2. 速度代价未验证**

公开说法：三值 Bonsai 从 20 → 10-11 tok/s。

但**本机实测基线是 32.8 tok/s**，不是 20。按比例减半可能是 16-17 tok/s。

而且循环会让计算量翻倍，8 GB 显存压力更大。

---

## 八、配件四：推测解码

### 8.1 n-gram（已启用）

```powershell
--spec-type ngram-mod
```

**实测（交替测量，基线两次一致）：**

| 任务 | 基线 | ngram-mod | 变化 |
|---|---|---|---|
| prose | 33.1 | 32.8 | -0.7% |
| code | 33.2 | 33.2 | **+0.2%** |
| **repeat** | 31.7 | **36.5** | **+15.5%** |
| list | 33.2 | 32.8 | -1.2% |
| **合计** | **32.8** | **33.9** | **+3.3%** |

**只有「复述」场景有实质收益。**

其他变体均无效：

| 配置 | 结果 |
|---|---|
| `ngram-simple` | -1.8% |
| `ngram-map-k` | -2.5% |
| `ngram-cache` | 启动失败 |

### 8.2 MTP（不可用）

`draft-mtp` 需要模型内建 `nextn_predict_layers`。**本模型没有这个字段。**

Qwen4 有（`nextn_predict_layers = 1`），Bonsai 没有。

---

## 九、硬件适配：8 GB 卡的实际上限

### 9.1 KV cache 的真实成本

只有 16 层需要 KV cache（48 个 GDN 层用固定大小的循环状态）：

```
KV = 2（K和V）× 16层 × 4头 × 256维 × ctx × bytes
```

| ctx | f16 | q8_0 | **q4_0** |
|---|---|---|---|
| 8192 | 0.57 GB | 0.31 GB | **0.16 GB** |
| 16384 | 1.14 GB | 0.62 GB | 0.31 GB |
| 32768 | 2.28 GB | 1.24 GB | 0.62 GB |
| 65536 | 4.56 GB | 2.48 GB | 1.24 GB |

### 9.2 实测显存占用

| ctx | 显存净增 | 剩余 | 结果 |
|---|---|---|---|
| **8192** | **6,457-6,561 MiB** | 1,186 MiB | ✅ 可用 |
| 32768 | 7,131 MiB | **121 MiB** | ❌ 生成卡死 |

**关键：KV cache 不是瓶颈，权重才是。**

```
27B 三元权重         5.58 GiB
计算缓冲 + CUDA 上下文   约 1 GB
合计                  约 6.5 GB
```

8 GB 卡减去 6.5 GB，只剩 1.5 GB。32K 上下文需要额外 0.6-2.3 GB，超出余量。

### 9.3 结论

**原生上下文 262144，8 GB 卡的实际上限是 8192。**

这不是配置问题，是硬件限制。12 GB 的卡（如 RTX 5070）可以跑 32K 到 62 tok/s。

---

## 十、当前生效的配置

```python
"bonsai": {
    "ctx": 8192,
    "extra": [
        "-ctk", "q4_0",
        "-ctv", "q4_0",
        "--spec-type", "ngram-mod",
    ],
}
```

| 指标 | 值 |
|---|---|
| 显存净增 | 约 6.5 GB |
| 剩余显存 | 约 1.2 GB |
| 速度 | 32.8 → 33.9 tok/s |
| 7217 token 输入 | 9.8s |

**没有 `-cmoe`**：Bonsai 是稠密模型（`feed_forward_length = 17408`，无
`expert_count`），MoE 参数对它无效。Qwen4 的配置不能照搬。

---

## 十一、方法说明

所有数据来自直接解析 GGUF 头。

解析时的三个坑：

1. **值类型 `6` 是 float32** —— 漏掉会 `KeyError` 中断
2. **大数组要跳过而不是读入** —— `tokenizer.ggml.tokens` 有 248,320 项
3. **`ggml type` 要单独解析** —— 张量头里在维度之后，4 字节

统计参数量的方法：读出每个张量的维度，相乘得元素数，求和。**这不是实际字节数**
（三值量化的实际存储远小于元素数），只是参数规模。

---

## 十二、一句话概括

**一个 64 层的混合注意力模型（48 GDN + 16 全注意力），用三值权重压到 5.58 GiB，
靠 PrismML 的 Hadamard 变换保住精度；原生支持 262144 上下文，但 8 GB 显存只够跑
8192；配件里 n-gram 推测解码已启用（+3.3%），循环适配器存在但需要编译未合并的
PR 分支。**
