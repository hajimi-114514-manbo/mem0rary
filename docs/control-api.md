# control-api.md - HTTP control plane reference
#
# Everything the GUI can do, plus a few things it cannot, is reachable here so
# an external agent can drive the harness without a human clicking.
#
# Base URL: http://127.0.0.1:8099

# Control API

外部代理（DSH 等）用它完全操控 Bonsai Harness。

## DSH 直连（最快的一条路）

DSH 里最省事的做法是让一个脚本去调 HTTP，而不是去折腾 socket。

```python
# dsh_bonsai.py
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8099"


def _call(path, body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def run_task(task, cwd=None, timeout=600):
    # Run one task and wait for it. Returns the final answer dict.
    body = {"task": task, "max_steps": 10}
    if cwd:
        body["cwd"] = cwd
    job = _call("/task", body)["data"]["job"]

    t0 = time.time()
    while time.time() - t0 < timeout:
        d = _call("/jobs/" + job)["data"]
        if d.get("state") in ("done", "error", "cancelled"):
            if d.get("state") != "done":
                raise RuntimeError(d.get("error") or d.get("state"))
            return d.get("result")
        time.sleep(2)
    raise TimeoutError("job %s did not finish in %ds" % (job, timeout))


if __name__ == "__main__":
    print(run_task("Answer in one word: what is 2+2?"))
```

**实测**（2026-12-07，模型已加载）：

```
/health   -> {"ok": true, "data": {"status": "ok", "port": 8099}}
/status   -> active=bonsai, vram_used_mib=7767, loaded=true
POST /task-> {"ok": true, "data": {"job": "a21f79bd1581"}}
轮询      -> state=done, 6.0 seconds
result    -> {'answer': '4', 'session_id': '20261207-173057-24debe'}
```

**要点**：

- **端口 8099**，只监听 `127.0.0.1`。GUI 启动时会自动拉起它，不用手动开。
- **长任务必须轮询**。27B 在这张卡上一次操作要 9-20 秒，切模型 40-50 秒，
  HTTP 客户端早超时了。
- **返回体是两层**：`{"ok": true, "data": {...}}`。`job` 在 `data` 里。
- **答案在 `result.answer`**，不是 `result` 本身。
- **模型必须先加载**，否则 `/task` 报「没有已加载的模型」。
  用 `POST /models/switch {"key": "bonsai"}`，或点 GUI 左侧「加载」。

### 从 DSH 用 shell 工具调

DSH 的 `pwsh` 工具可以直接跑：

```powershell
$body = @{ task = "用一句话回答：2+2 等于几？只给数字。" } | ConvertTo-Json
$r = Invoke-RestMethod -Uri http://127.0.0.1:8099/task -Method Post `
     -Body $body -ContentType 'application/json'
$job = $r.data.job
Start-Sleep -Seconds 2
(Invoke-RestMethod "http://127.0.0.1:8099/jobs/$job").data.result.answer
```

### 排错

| 现象 | 原因 |
|---|---|
| 连接被拒绝 | 端口 8099 没起。手跑 `python src\control_api.py`，或重开 GUI |
| `没有已加载的模型` | 模型没加载。先 `POST /models/switch` |
| job 一直 running | 模型在忙。`/status` 看 `vram_used_mib` |
| GUI 日志写 `control api: already running on 8099` | 正常，端口被占用说明服务在跑 |

> 旧日志写的是 `control api started: False`，那个 False 既表示「已在运行」也表示
> 「启动失败」，容易被误读成「服务没起来」。现在会写清楚是哪种情况。

---

## 启动

```powershell
D:\Python312\python.exe D:\Tools\bonsai-agent\src\control_api.py
```

或随 GUI 一起起（`bonsai-ui.ps1` 会自动拉起）。端口 `8099`，只监听 `127.0.0.1`。

## 设计要点

**长任务返回 job id，需要轮询。** 27B 模型在这张卡上一次操作要 9-20 秒，模型切换要 40-50 秒，HTTP 客户端早超时了。

**触碰模型的任务串行执行。** 两个并发切换会在同一个显存预算上打架，留下半加载状态。用一把全局锁。

**只用标准库。** 这台机器上加依赖是摩擦，接口面也不大。

## 响应格式

所有端点统一：

```json
{"ok": true,  "data": ...}
{"ok": false, "error": "..."}
```

异步端点返回 `202` + `{"ok":true,"data":{"job":"<id>"}}`。

---

## 只读端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 存活检查 |
| GET | `/status` | 汇总：模型 / 记忆 / 会话 / 工具存储 / 任务 |
| GET | `/models` | 模型目录与驻留状态 |
| GET | `/sessions` | 会话列表（最多 200） |
| GET | `/sessions/{id}` | 单个会话的完整事件流 |
| GET | `/memory/state` | 状态卡（原始 + 解析后） |
| GET | `/memory/decisions` | 生效中的决策 |
| GET | `/memory/search?q=...` | 关键词检索，返回 top-2 片段 |
| GET | `/reviews` | 待审队列（被拒绝的自动写入） |
| GET | `/jobs` | 所有任务（不含结果，轻量） |
| GET | `/jobs/{id}` | 单个任务 + 结果 |

### `/status` 返回示例

```json
{
  "models": {
    "active": "bonsai",
    "vram_used_mib": 7829,
    "entries": [...]
  },
  "memory": {"state": {...}, "active_decisions": 9},
  "sessions": 5,
  "tool_store": {"raw_files": 2, "raw_bytes": 614},
  "jobs": {"total": 3, "running": 0},
  "tools": ["run_cmd", "read_file", "write_file", "final_answer"]
}
```

---

## 异步端点（返回 job）

| 方法 | 路径 | body | 说明 |
|---|---|---|---|
| POST | `/models/switch` | `{"key":"bonsai"}` | 卸载旧模型后加载 |
| POST | `/models/unload` | — | 释放全部显存 |
| POST | `/task` | `{"task":"...", "cwd":"?", "session_id":"?", "max_steps":10}` | 跑一个 agent 任务 |
| POST | `/dream` | `{"force":false}` | 整理新事件 |

`key` 取值：`bonsai`（当前只有这一个模型）。

### job 生命周期

```
queued -> running -> done | error | cancelled
```

轮询 `/jobs/{id}`，`state` 进入终态后读 `result`。

`DELETE /jobs/{id}` 设置取消标志。任务在步与步之间检查它，不会中途硬杀；模型调用本身不可中断。

---

## 同步写端点

| 方法 | 路径 | body | 说明 |
|---|---|---|---|
| POST | `/memory/decision` | `{"topic":"...","value":"...","topic_key":"..."}` | 写一条决策（过防护校验） |
| POST | `/memory/event` | `{"text":"...","role":"external"}` | 追加一条事件 |

`/memory/decision` 会走 `write_guard`：
- 多维度值（如「预算30万；日期1月1日」）→ **返回 400 拒绝**
- key 碎片（`project.a.budget`）→ 自动归并到 `projecta.budget`
- 缺维度 key（`budget`）→ 进待审队列

---

## 完整调用示例

### Python

```python
import json, time, urllib.request

BASE = "http://127.0.0.1:8099"

def call(method, path, body=None, timeout=30):
    data = json.dumps(body, ensure_ascii=False).encode() if body else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

# 1. 看状态
print(call("GET", "/status")["data"]["models"]["active"])

# 2. 切模型（异步）
jid = call("POST", "/models/switch", {"key": "bonsai"})["data"]["job"]
while True:
    j = call("GET", "/jobs/" + jid)["data"]
    if j["state"] in ("done", "error", "cancelled"):
        break
    time.sleep(2)
print(j["state"], j["result"])

# 3. 跑任务
jid = call("POST", "/task",
           {"task": "统计 src 下有多少个 .py 文件"})["data"]["job"]
while True:
    j = call("GET", "/jobs/" + jid)["data"]
    if j["state"] in ("done", "error", "cancelled"):
        break
    time.sleep(2)
print(j["result"]["answer"])
print("steps:", len(j["result"]["steps"]))
```

### PowerShell

```powershell
$b = "http://127.0.0.1:8099"
Invoke-RestMethod "$b/status"

# 切模型
$job = (Invoke-RestMethod "$b/models/switch" -Method Post `
        -ContentType 'application/json' -Body '{"key":"bonsai"}').data.job
do {
    Start-Sleep 2
    $j = Invoke-RestMethod "$b/jobs/$job"
} while ($j.data.state -notin 'done','error','cancelled')
$j.data.result.lines
```

### curl

```bash
curl http://127.0.0.1:8099/status
curl -X POST http://127.0.0.1:8099/task \
     -H "Content-Type: application/json" \
     -d '{"task":"列出 src 下的 py 文件"}'
curl http://127.0.0.1:8099/jobs/<id>
```

---

## 实测数据

| 操作 | 耗时 |
|---|---|
| `POST /models/switch`（冷加载 Bonsai） | **4.3 – 15 s** |
| `POST /task`（2 步工具调用） | **44 s** |
| `GET /status` | < 100 ms |
| `GET /memory/search` | < 50 ms |

### 一个值得注意的验证

同一句任务「统计 src 下有多少个 .py 文件」：

| 活动模型 | steps | 答案 |
|---|---|---|
| `vision` | 1 | 「2 个」❌ 没调工具 |
| `bonsai` | 2 | 「17 个（含子目录）」✅ 调了工具 |

`steps` 是判断模型有没有真的用工具的好信号。视觉模型不做工具调用，只能靠猜。

---

## 测试

```powershell
D:\Python312\python.exe D:\Tools\bonsai-agent\tests\test_control_api.py
```

覆盖 20 个端点，含拒绝路径（多维度决策必须被 400 拒绝）和端到端任务。

实测输出：`ALL PASSED`。
