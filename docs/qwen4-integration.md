# Qwen4 接入说明

> 2026-12-06
> 状态：**代码已就绪，实测未完成**（模型下载中）

---

## 一、当前状态一览

| 项 | 状态 | 说明 |
|---|---|---|
| 模型文件下载 | 🔄 进行中 | 23.4 GB，约 39% |
| `MODELS["qwen4"]` 条目 | ✅ 已加 | 含必需参数 |
| `start-qwen4.ps1` | ✅ 已写 | 含状态/停止/卸载保护 |
| 模型互斥 | ✅ 三层保护 | 见第五节 |
| 按模型记忆隔离 | ✅ 已实现 | 见第六节 |
| UI 模型选择器 | ✅ 已加 | 下拉框切换 |
| **实际能否加载** | ❓ **未验证** | |
| **速度 / 质量** | ❓ **未验证** | |

**这份文档记录的是设计和防护，不是实测结论。** 凡标 🔄 或 ❓ 的，都还没有数据。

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
# 最小配置，先试通
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Ctx 4096

# 如果 OOM，把 MoE 专家挪到 CPU
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Ctx 4096 -CpuMoe 8

# 还不够
D:\Tools\bonsai-agent\src\core\start-qwen4.ps1 -Ctx 2048 -CpuMoe 16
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
| `--load-mode mmap` | 权重文件映射，不整体载入内存 |
| `--lazy-mode on` | 惰性读取 per-layer 张量 |
| `-ot per_layer_token_embd=CPU` | **engram 指派到 CPU/磁盘** |
| `--min-p 0.01` | 防低比特量化循环 |
| `--presence-penalty 1.5` | 同上 |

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

## 九、为什么用 `llama-prism` 而不是新编一份

`D:\scripts\ai\llama-prism`（build 12232, commit f70247610, 2026-11-26）里
**已经有 Qwen4 实现**：

```
D:/a/llama.cpp/llama.cpp/src/models/qwen4exp.cpp
llama_model_qwen4exp
graph_mtp                        ← MTP 投机解码
llm_graph_input_qwen4exp_ple     ← PLE = engram
per_layer_token_embd             ← engram 的 tensor 名
```

必需参数也都支持：

| 参数 | 状态 |
|---|---|
| `--load-mode` | ✅ |
| `--lazy-mode` | ✅ |
| `--override-tensor` | ✅ |
| `--n-cpu-moe` | ✅ |

**同时能跑 Bonsai**（实测 pp 329 t/s, tg 27 t/s），所以不需要两份二进制。

官方说 Qwen4 支持从 [llama.cpp #33626](https://unsloth.ai/docs/models/qwen4)
之后的主线开始，而这份构建比那个 PR 更早——说明 PrismML 分支提前合入了。

---

## 十、如果跑不起来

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

## 十一、参考

- [Unsloth Qwen4 指南](https://unsloth.ai/docs/models/qwen4) — 硬件要求、参数、量化对比
- [Qwen 官方 GitHub](https://github.com/QwenLM/qwen4) — 架构说明
- [HF 仓库](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF)（需代理）
- 镜像：`https://hf-mirror.com/unsloth/Qwen4-35B-A3B-GGUF`
