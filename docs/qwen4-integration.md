# Qwen4 接入说明

> 2026-12-06
> 状态：**代码已就绪，实测未完成**（模型下载中）

---

## 一、当前状态一览

| 项 | 状态 | 实测值 |
|---|---|---|
| 模型文件 | ✅ 完整 | 21.79 GB（11.06 + 10.73） |
| 加载 | ✅ 成功 | 不到 20 秒 |
| 推理 | ✅ 正常 | 中文无乱码，代码正确 |
| 速度 | ✅ **12.9-26.6 tok/s** | Bonsai 是 27 tok/s |
| 内存占用 | ⚠️ **2.7 → 8.0 GB** | 启动后 2.7，推理后涨到 8.0，见 10.9 |
| 显存占用 | ✅ **2.8-3.1 / 8.2 GB** | 留 5 GB |
| **日常可用性** | ✅ **可用** | |

**结论：加上 `-cmoe` 之后速度、显存都大幅改善，可以日常使用。**

但要看清内存的完整曲线：`-cmoe` 让专家变成页面缓存，**启动时只占 2.7 GB，
推理后涨到 8.0 GB 并稳定在那里**。这不是泄漏，是页面缓存正常行为，
但也意味着"省内存"只在启动瞬间成立。详见 10.9。

---

## 二、硬件现实

```
GPU:  RTX 4060 Laptop, 8188 MiB
RAM:  15.8 GB 总量，实测可用约 4 GB
SSD:  NVMe，D 盘剩 152 GB
```

### 两者的预算差

| | Bonsai 27B | Qwen4 35B-A3B |
|---|---|---|
| 权重文件 | 5.58 GB | 11.06 + 10.73 GB |
| 上下文 | 8192 | 原生 1M |
| 应用层规划 | 6K | 未定（先按 4096 起测） |
| 检索预算 | 1800 token | 未定 |

**上下文差了两个数量级。** Bonsai 的记忆架构整个是为 6K 设计的——组块 3 个、
检索 1800 token、降级阶梯。Qwen4 用同一套配置是浪费，但它现在还没跑起来，
所以没有数据支撑该怎么调。

这也是两个模型必须分开记忆的原因之一：`profiles.py` 的预算表是按 Bonsai
调的，Qwen4 需要另一套。

### Qwen4-35B-A3B 的真实构成

这个模型标称 35B，但**实际是 57B 参数**：

| 部件 | 体积 | 说明 |
|---|---|---|
| 主体权重 | 11.06 GB | UD-IQ2_XXS |
| **engram（n-gram 表）** | **10.73 GB** | 独立文件，可放磁盘 |
| 合计下载 | 23.4 GB | |

**关键：engram 放 SSD，按需读取。** 这是 8 GB 显存能跑的前提。

### 官方硬件要求（RAM + VRAM 合计）

| 量化 | 要求 | 你的条件 |
|---|---|---|
| 1-bit（IQ1_S） | 10-11 GB | ✅ 但精度只剩 89.6% |
| **2-bit（IQ2_XXS）** | **12-16 GB** | ⚠️ 需腾内存 |
| 3-bit | 17-19 GB | ❌ |

参考实测：有用户用 **8GB RTX 4070 Laptop + 16GB RAM** 跑 UD-IQ2_XXS，
达到 **42 tok/s decode**。

---

## 三、快速开始

### 前置：腾内存

目标 **12 GB 可用**。当前 4 GB。

```powershell
# 看谁在占
Get-Process | Group-Object ProcessName | ForEach-Object {
    [pscustomobject]@{
        名字 = $_.Name
        MB = [math]::Round((($_.Group | Measure-Object WorkingSet64 -Sum).Sum)/1MB)
    }
} | Sort-Object MB -Descending | Select-Object -First 10
```

实测可腾出的（2026-12-06 数据）：

| 程序 | 占用 |
|---|---|
| 木偶工作室（l2d_rig_qt.py） | 1,523 MB |
| msedge（20 个进程） | 1,581 MB |
| QQ | 882 MB |
| Notepad ×2 | 151 MB |
| 小计 | **约 4.1 GB** |

加上当前 4 GB → **约 8 GB**。还差 4 GB，靠页面文件兜底（D 盘有 24-40 GB）。

### 启动

```powershell
# 脚本默认已是验证过的配置（-cmoe + -lzm on + q8_0 KV cache）
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Ctx 4096
```

实测这个配置占 **2.7 GB 内存 + 2.8 GB 显存**，系统保留 8.3 GB 可用，
速度 **12.9-26.6 tok/s**。不需要再调。

需要更省时（跑其他程序时）：

```powershell
# 上下文减半，KV cache 和页面压力都降低
start-qwen4.ps1 -Ctx 2048

# KV cache 用更低比特
start-qwen4.ps1 -Ctx 4096 -CacheType q4_0
```

### 查看/停止

```powershell
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Status
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Stop
```

### 切回 Bonsai

```powershell
D:\Python312\python.exe D:\Tools\bonsai-agent\src\core\model_manager.py switch bonsai
```

或在 GUI 里用模型下拉框选「Bonsai 27B」。

---

## 四、参数详解

### 必需参数（不加会失败或输出错乱）

| 参数 | 作用 |
|---|---|
| `-cmoe` | **MoE 专家放 CPU 侧，由 OS 换页到 SSD** —— 最关键的一个 |
| `-lzm on` | engram 按需从磁盘读（`auto` 只覆盖 >4 GiB 的张量，够不到） |
| `-ot per_layer_token_embd=CPU` | engram 指派到 CPU 侧 |
| `--load-mode mmap` | 权重文件映射，不整体载入 |
| `-ctk q8_0 -ctv q8_0` | KV cache 量化（主线没有 `pq2_0m`） |
| `--min-p 0.01` | 防低比特量化循环 |
| `--presence-penalty 1.5` | 同上 |

**`-cmoe` 不是可选项。** 不加它：6.1 GB 内存、显存占满、3.9 tok/s。
加了：2.7 GB、2.8 GB 显存、12.9-26.6 tok/s。

最后两个不是调优，是 **Unsloth 实测必需**：

> When using smaller quants like UD-IQ1_S, UD-IQ1_M and UD-IQ2_XXS, set min_p=0.01
> and use a presence_penalty=1.5 — we found smaller quants to sometimes loop.

### 绝不能加的参数

| 参数 | 为什么不行 |
|---|---|
| `--mlock` | 把权重锁在内存里，16 GB 机器直接 OOM，且抵消 mmap |

### 建议参数

| 参数 | 值 | 说明 |
|---|---|---|
| `-ctx` | 4096 起 | 上下文从小学起，OOM 时先降这个 |
| `-ngl 99` | 全部层进 GPU | 显存不够时 llama.cpp 会自动溢出 |
| `--n-cpu-moe N` | 8 起试 | MoE 专家放 CPU 的层数 |
| `--jinja` | 开 | 工具调用需要（harness 依赖） |

### 采样参数（官方推荐）

| 模式 | temp | top_p | top_k |
|---|---|---|---|
| Thinking（默认） | 1.0 | 0.95 | 20 |
| Non-thinking | 0.7 | 0.80 | 20 |

低比特量化额外要 `min_p=0.01` + `presence_penalty=1.5`。

---

## 五、模型互斥：三层保护

8 GB 卡上**同时跑两个模型不是变慢，是 OOM**。

### 第 1 层：按端口扫描

```python
for key, spec in MODELS.items():
    if spec["port"] != keep_port and port_listening(spec["port"]):
        kill_port(spec["port"])
```

### 第 2 层：按进程名兜底

```python
# 手动启动的 llama-server 不在 MODELS 里，按名字找出来
pids = Get-Process -Name llama-server | Select Id
```

### 第 3 层：加载前检查

```python
if port_listening(spec["port"]):
    lines.append("端口 %d 仍被 %s 占用，拒绝加载" % (port, owner))
    return False, lines
```

**第 3 层最关键。** 没有它，`load()` 发现端口已开就返回成功——**你在跟错误的
模型对话，而 UI 显示切换成功**。

### 实测验证

```
端口被 python.exe 占用
→ switch 返回 False
→ 「端口 8090 被非 llama-server 进程占用：python.exe (PID 23360)。不会动它。」
```

`kill_port()` 还有身份检查，只杀 `llama-server.exe`，不会误杀别的程序。

---

## 六、记忆隔离

### 为什么必须隔离

**1. dream 是模型驱动的**

dream 读事件、抽决策。4-bit 模型读错一张表会写下 27B 模型绝不会写的决策，
然后下一个 Bonsai 会话把它当既定背景。**静默污染。**

**2. 预算不同**

```
Bonsai  6K 规划，1800 token 检索
Qwen4   1M 原生上下文
```

### 布局

```
data/memory/sessions/
  bonsai/<id>/     按模型分区
  qwen4/<id>/
  <id>/            旧会话，仍可访问
```

### Global 故意共享

「用中文回答」「简洁」描述的是**用户**，不是模型权重。

分区它会让你每次切换都得重教偏好。

### 解析规则

| 情况 | 行为 |
|---|---|
| meta 有 `model` | 分区，用那个模型的树 |
| 显式传入 model | 分区 |
| 两者都没有 | **legacy 路径，不变** |

**绝不猜测。** 第一版 `session_dir()` 在找不到 meta 时回退到
`active_model()`，导致同一个 session 在切换模型前后解析到不同目录——三个
测试套件同时失败才定位到。

---

## 七、已知问题与风险

### 7.1 下载速度慢且不稳

```
hf-mirror:      单连接 0.6 MB/s，8 段并行 1.1 MB/s
modelscope.cn:  0.25 MB/s（更慢，不用）
```

**并行到 8 段就没有增益了**——瓶颈是镜像出口带宽，不是连接数。

### 7.2 进度显示有陷阱

用 `hf download` 时，临时文件叫 `.incomplete`，目标 `.gguf` 一直是 0 字节，
看起来像没下载。实际数据在临时的 `.incomplete` 里。

**改用 curl 分段下载后没有这个问题。**

### 7.3 `curl -C -` 的坑

镜像断连时 `curl` 返回 **exit 0**（成功），实际只下了一半。

第一版脚本信任 exit code，结果文件只下了 172 MB 就被判定完成。

现在脚本核对**字节数**，不符就重试。

### 7.4 内存可能真的不够

```
需要 12 GB，当前可用 4 GB
```

即使关掉木偶、Edge、QQ（腾 4.1 GB），也只有 8 GB。

**兜底方案**：`--n-cpu-moe` 让 MoE 专家走内存，再由页面文件换出。但这会
变慢——如果太慢，说明这个硬件跑不动 35B。

### 7.5 加载时间未知

11 GB 权重从 SSD 走 mmap，首次加载可能**几分钟**。`start-qwen4.ps1` 的
超时设的是 10 分钟。

---

## 八、下载完成后的验证清单

```powershell
# 1. 核对字节数
$f1 = 'D:\scripts\ai\models\qwen4-35b-a3b\Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf'
$f2 = 'D:\scripts\ai\models\qwen4-35b-a3b\Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf'
"{0:N0} / 11876524128" -f (Get-Item $f1).Length
"{0:N0} / 11520258240" -f (Get-Item $f2).Length

# 2. 确认架构
& D:\scripts\ai\llama-prism\llama-gguf.exe $f1 2>&1 | Select-String 'architecture'

# 3. 腾内存
#    关掉木偶工作室、Edge、QQ

# 4. 启动
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Ctx 4096

# 5. 验证响应
curl http://127.0.0.1:8090/v1/chat/completions `
  -H "Content-Type: application/json" `
  -d '{\"model\":\"qwen4\",\"messages\":[{\"role\":\"user\",\"content\":\"说一个字\"}],\"max_tokens\":8}'

# 6. 看速度
#    日志里有 tokens/s
```

---

## 九、两个构建各管一个模型（实测修正）

原来以为 `llama-prism` 一个构建就够，因为二进制里 grep 得到 `qwen4exp` 字样。
**这个判断是错的**，实际加载时才发现：

```
error loading model vocabulary: unknown pre-tokenizer type: 'qwen4'
```

架构代码在，分词器不在。两者是分开注册的。

### 实测对比

| 能力 | `llama-prism` b12232 | `llama-new` b13024 |
|---|---|---|
| `dequantize_ptq1_0`（Bonsai 三元） | ✅ | ❌ |
| `qwen4` pre-tokenizer | ❌ | ✅ |
| `qwen4exp` 架构 | ✅ | ✅ |
| `pq2_0m` KV cache | ✅ | ❌ |
| `per_layer_token_embd`（engram） | ✅ | ✅ |

**没有一个是全能的。**

| 模型 | 用哪个构建 |
|---|---|
| Bonsai 27B | `D:\scripts\ai\llama-prism\llama-server.exe` |
| Qwen4 35B-A3B | `D:\scripts\ai\llama-new\bin\llama-server.exe` |

`llama-new` 是 b13024（`1.1.1-dev`，commit `2ed8d0971`），从 GitHub release 下的
`cudart-llama-bin-win-cuda-13.5-x64.zip`（406 MB，含 CUDA 运行时）。

### `pq2_0m` 只有 prism 有

这是 PrismML 分叉加的类型，主线没有。所以：

- 用 prism 跑 Bonsai：可以用 `-ctk pq2_0m`
- 用 new 跑 Qwen4：只能用 `-ctk q8_0` 或更低

### 教训

**grep 二进制里的字符串不等于运行时支持。** `qwen4` 出现多次，但那是
`qwen4exp.cpp` 里的架构名，不是 tokenizer 注册表。唯一可靠的验证是实际加载。

---

## 十、实测记录（2026-12-06）

### 10.1 加载

```
构建:  b13024 (1.1.1-dev, commit 2ed8d0971)
模型:  Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf
耗时:  不到 20 秒（mmap 从 SSD 惰性读取，不是全量载入）
日志:  model loaded / listening on http://127.0.0.1:8090
```

比预期快很多。11 GB 权重走 mmap，内核只读真正访问到的页。

### 10.2 推理速度

| 问题 | 耗时 | 输出 token | 速度 |
|---|---|---|---|
| 用一句话说明递归 | 8.7 秒 | 34 | 3.9 tok/s |
| list 和 tuple 的区别 | 35.9 秒 | 172 | 4.8 tok/s |

**对比 Bonsai：27 tok/s。Qwen4 慢 6 倍。**

原因不是模型本身——3B 激活参数理论上更快。瓶颈是**权重在磁盘上**：每个
token 都要从 SSD 读一部分专家权重，NVMe 随机读成为天花板。

### 10.3 资源占用（优化前的数字）

```
内存:  6,122 MB  （其中 engram 走主机内存）
显存:  7,681 / 8,188 MiB  （几乎占满）
系统内存可用: 0.4 GB
```

**0.4 GB 意味着开个浏览器就可能 OOM。** 停掉后内存回到 10.1 GB、显存回到 7.4 GB。

这是**优化前**的数字。10.6 会给出加 `-cmoe` 之后的结果，10.9 补充内存的真实曲线。

### 10.4 参数错误的两个坑

**坑 1：`pq2_0m` 在主线不存在**

b13024 没有这个类型。用在 prism 上验证过的参数套过来会失败。

```
prism: -ctk pq2_0m  ✅
new:   -ctk pq2_0m  ❌
```

**坑 2：`reasoning_effort` 的合法值和位置**

Qwen4 的 chat template 只认四个值，实测（b13024）：

| 值 | 结果 |
|---|---|
| `off` | ✅ reasoning=0 字 |
| `low` | ✅ 69 字 |
| `high` | ✅ 85 字 |
| `xhigh` | ✅ 90 字 |
| **`medium`** | ❌ **400/500「Unexpected reasoning effort」** |
| `minimal` | ❌ 同上 |

**`medium` 不在合法集里。** 而 harness 的默认模式名就叫 `medium`。

而且字段位置也必须是顶层：

```json
// 错：放进 chat_template_kwargs
{"chat_template_kwargs": {"reasoning_effort": "off"}}
// 服务端报：Conflicting thinking settings

// 对：顶层
{"reasoning_effort": "off"}
```

`reasoning_budget: 0` 无效（仍有 178 字思考，且回答被截断）。

**这是一个真实的 UI 缺陷，已经修了**（见 10.10）。

**不关思考的问题**：思考会吃掉 token 预算。120 token 里思考占 90 多字，
最终回答只输出了「递归」两个字就断了。用 `xhigh` 时更明显——732 字思考
把 200 token 全部耗尽，回答是空的。


### 10.5 中文编码

用 PowerShell 的 `Invoke-RestMethod` 发中文，模型收到的是问号：

```
模型回复: "I'm only seeing question marks"
```

PS 5.1 默认不是 UTF-8。用 Python 加 `ensure_ascii=False` + 显式
`charset=utf-8` 就正常了。**这不是模型问题。**

### 10.6 优化成功了，而且是全面的

原来以为"省内存必然降速"，这个判断**错了**。加 `-cmoe` 之后：

| 配置 | 内存 | 显存 | 系统可用 | 速度 |
|---|---|---|---|---|
| 原（`-ot ple=CPU`） | 6,122 MB | 7,681 MiB | 0.4 GB | 3.9-4.8 tok/s |
| **`-cmoe -lzm on`** | **2,693 MB** | **2,834 MiB** | **8.30 GB** | **12.9-26.6 tok/s** |

**内存 -56%，显存 -63%，系统可用 ×20，速度 ×2-5。**

### 10.7 为什么反直觉

关键在于**省下来的显存正好用在最需要的地方**：

```
原配置
  MoE 专家 → 显存 → 8 GB 占满
  attention + KV cache → 挤不下 → 解码等显存 → 慢

加 -cmoe
  MoE 专家 → CPU 侧 → 成为页面缓存候选 → 紧张时自动换到 SSD
  attention + KV cache → 显存充裕 → 解码不等 → 快
```

**"少占内存"和"慢"之间没有必然联系**——取决于省下来的是什么、换到哪去。

原来的假设是"两种配置服务同样的数据"，实际不是：专家权重是**随机访问、
可以惰性换入**的，而 attention 和 KV 是**每 token 都要**的。把前者换出去、
把后者留在显存里，总延迟反而下降。

### 10.8 MTP 子模型不需要动

模型里有 `qwen4exp.nextn_predict_layers = 1`，是投机解码子模型。但：

- 它**默认不启用**，要 `--spec-draft` 显式开启
- 它只有约 3 MB（日志里 `blk.40.nextn.*` 加起来）

**它不是资源问题，也不是质量问题的来源。** 想让它"自己思考"只需不传
`--spec-draft`，默认就是关的。

真正吃内存的是 **PLE（engram，10.73 GB）**，而它不能关：

> Combined with n-gram embeddings, the architecture **improves model quality
> without extra compute** — 官方 README

关掉 PLE 模型就不是 Qwen4 了，只剩一个普通 MoE。正确做法是让它按需从磁盘读
（`-lzm on` + `-ot ...=CPU`），而不是禁用。

---

### 10.9 内存的真实曲线（重要修正）

前面说的"2,693 MB"是**启动后、还没推理时**的数字。跑几个问题之后：

```
启动后 40 秒（未推理）:  2,693 MB
跑 3 个问题后:           7,962 MB
再空闲 15 秒:            7,962 MB（稳定，不涨也不落）
```

**不是泄漏，是页面缓存。**

`-cmoe` 把 MoE 专家交给 CPU 侧，它们是 mmap 映射的文件页。推理时 OS
按需把它们读进内存——读进来之后**不会主动释放**，因为物理内存还够。
等到内存紧张时，OS 才会把它们换出去。

所以 `-cmoe` 的真实收益不是"永久省 3.4 GB 内存"，而是：

| 指标 | 收益 |
|---|---|
| 启动速度 | 只读 2.7 GB，快 |
| 显存 | **真实省 63%**（专家确实不在显存里） |
| 内存 | **可被 OS 回收**（而不是进程私有、动不得） |
| 速度 | **真实快 2-5 倍** |

**最后一条才是关键**：显存空出来的部分给了 attention 和 KV cache，
所以解码不等显存。内存这边虽然最终也涨到 8 GB，但那是**可回收**的，
和进程私有内存有本质区别。

### 实测到的系统余量

```
内存: 1.8 GB 可用（跑了几个问题后）
显存: 3.1 / 8.2 GB 已用
页面文件: 45.5 GB 可用
```

**物理内存偏紧，但页面文件充足。** 实际表现是没有卡顿——因为真正需要
快速访问的数据在显存里，被换出去的专家是一次性读取。

### 对你的实用建议

| 场景 | 建议 |
|---|---|
| 专心写代码，不跑别的 | Qwen4 可用，速度接近 Bonsai |
| 同时开浏览器/木偶 | 用 Bonsai，或者接受换页带来的偶发停顿 |
| 需要长上下文 | Qwen4，但别同时跑重程序 |


### 10.10 UI 曾对 Qwen4 完全不可用

`thinking_payload()` 原来无条件返回：

```python
{"enable_thinking": True, "reasoning_effort": "medium"}
```

调用方一律塞进 `chat_template_kwargs`。切到 Qwen4 后**每一条消息都 500**：

```
Jinja Exception: Unexpected reasoning effort medium
```

这个错误从模板里抛出来，读起来像服务端崩溃，实际是参数不合法。

修复方式：`thinking_payload()` 改为按模型返回**完整片段**，调用方用
`payload.update(...)` 合并而不是赋值。

| 模型 | 返回 |
|---|---|
| Bonsai | `{"chat_template_kwargs": {"enable_thinking": bool, "reasoning_effort": str}}` |
| Qwen4 | `{"reasoning_effort": "off" \| "low" \| "high" \| "xhigh"}` |

模式映射：

| harness 模式 | Bonsai effort | Qwen4 effort |
|---|---|---|
| `off` | 不传 | `off` |
| `medium` | `medium` | **`high`**（`medium` 不合法） |
| `xhigh` | `xhigh` | `xhigh` |

三个调用点（`worker.py`、`control_api.py`、`harness.py`）都已改为 `update`。

端到端验证：

```
✅ 模式 off     reasoning=0 字    正常回答
✅ 模式 medium  reasoning=263 字  正常回答
✅ 模式 xhigh   reasoning=732 字  回答被预算截断（预期行为）
```


---

## 十一、如果跑不起来

按顺序试：

| 步骤 | 动作 | 代价 |
|---|---|---|
| 1 | 降 `-Ctx` 到 2048 | 上下文变短 |
| 2 | 加 `--n-cpu-moe 8` → `16` → `24` | 变慢，省显存 |
| 3 | 关掉所有其他程序 | 不便 |
| 4 | 换 UD-IQ1_S（9.8 + 11.5 GB） | 精度 89.6%，省 1.3 GB |
| 5 | 放弃，等 Qwen4-4B | 需等官方发布 |

**第 5 项是现实选项。** Qwen4-4B 和 27B 官方已确认会开源，但**目前没有权重**。

---

## 十二、参考

- [Unsloth Qwen4 指南](https://unsloth.ai/docs/models/qwen4) — 硬件要求、参数、量化对比
- [Qwen 官方 GitHub](https://github.com/QwenLM/qwen4) — 架构说明
- [HF 仓库](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF)（需代理）
- 镜像：`https://hf-mirror.com/unsloth/Qwen4-35B-A3B-GGUF`
