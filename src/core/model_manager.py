# model_manager.py - start/stop the single local model
#
# Scope note: several models are defined in MODELS, but only ONE may be resident.
#
# Vision and the separate coding models were removed on 2026-12-04 because loading
# them alongside or instead of the chat model proved unreliable on an 8 GB card --
# each switch was an evict-then-load cycle fighting for the same VRAM, and the
# window sat through multi-second stalls.
#
# That constraint did not go away when Qwen4 was added; it became the reason the
# eviction path is fussy. Two models resident means an OOM, not a slowdown, so
# switch() refuses to load while anything still holds the port and unload_all()
# scans by process name as well as by port. OCR is unaffected: it is RapidOCR on
# onnxruntime, CPU only, and never goes through this module.
#
# Why PrismML's llama.cpp is required:
#   Bonsai's PTQ1_0 is a PrismML-private ternary quantization. Ollama cannot load
#   it (unsupported tensor "output.weight" size overflows, raised by its bundled
#   libllama.dll which has no prism.hadamard kernels). Only the PrismML fork
#   (b12232+) understands the format.
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request

BASE = r"D:\Tools\bonsai-agent"

# Every child process must be spawned without a console. A plain subprocess.run
# on Windows allocates one, and since the VRAM probe runs every few seconds the
# user sees a black window flash on a timer. pythonw has no console of its own,
# so these children were the only source of the flicker.
_NO_WINDOW = 0x08000000          # CREATE_NO_WINDOW
_STARTUPINFO = None
try:
    _STARTUPINFO = subprocess.STARTUPINFO()
    _STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _STARTUPINFO.wShowWindow = 0  # SW_HIDE
except Exception:
    pass


def _spawn_kwargs():
    """Kwargs that keep a console from appearing for a child process."""
    kw = {"creationflags": _NO_WINDOW}
    if _STARTUPINFO is not None:
        kw["startupinfo"] = _STARTUPINFO
    return kw
# Two builds, neither of which runs both models:
#   prism b12232 -- supports PTQ1_0 ternary, lacks the qwen4 pre-tokenizer
#   new   b13024 -- supports qwen4, lacks PTQ1_0
# The per-model bin below is what makes switching work; the module-level BIN is
# only a fallback for entries that do not set one.
BIN = r"D:\scripts\ai\llama-prism\llama-server.exe"
BIN_QWEN4 = r"D:\scripts\ai\llama-new\bin\llama-server.exe"
LOGS = os.path.join(BASE, "logs")
STATE_PATH = os.path.join(BASE, "data", "active_model.json")

PORT = int(os.environ.get("BONSAI_PORT", "8090"))

# Thinking is off at the request level (chat_template_kwargs.enable_thinking),
# but the server's template default still governs how much budget the model
# reserves for reasoning when a client does turn it on. Pinning the server to
# the lowest level keeps that reservation small for every caller, including the
# ones that forget to pass the flag.
#
# Thinking is not a continuous dial on this model; measured behaviour gives
# three meaningful states, not five levels:
#
#   off      no reasoning segment at all. Fastest, but tool-call quality drops
#            and a tight max_tokens can truncate mid-answer.
#   medium   documented speed/accuracy balance. Clearly cheaper than xhigh at
#            comparable accuracy when output is capped.
#   xhigh    the template default. Most accurate, but on a 4K window the trace
#            itself competes with the answer for the output budget.
#
# The template raises on anything else:
#   "Unexpected reasoning effort X. Supported types are xhigh (default), medium, and low."
# `low` is listed but does NOT behave as a cheaper tier -- it falls back close to
# xhigh, so treating it as "minimum" is wrong. llama.cpp's --help also mentions
# minimal/high/max, none of which reach this template; passing one is HTTP 500.
#
# Therefore this module exposes three states, not a slider.
# The server-side --reasoning-budget is GLOBAL: 0 means "end thinking
# immediately" for every request, which silently overrides a client that asks for
# thinking. It must stay -1 (unrestricted) so the per-request
# chat_template_kwargs.enable_thinking flag is actually the thing in control.
# Harness-level modes. "effort" here is the Bonsai value; Qwen4 does not accept
# "medium" at all, so qwen_effort carries the nearest legal value for that model.
REASONING_MODES = {
    "off":    {"effort": "medium", "enable_thinking": False, "qwen_effort": "off"},
    "medium": {"effort": "medium", "enable_thinking": True,  "qwen_effort": "high"},
    "xhigh":  {"effort": "xhigh",  "enable_thinking": True,  "qwen_effort": "xhigh"},
}

# Qwen4's template raises on anything outside this set (verified against b13024).
QWEN_EFFORTS = ("off", "low", "high", "xhigh")
REASONING_MODE = os.environ.get("BONSAI_REASONING_MODE", "off")
if REASONING_MODE not in REASONING_MODES:
    REASONING_MODE = "off"

_RM = REASONING_MODES[REASONING_MODE]
REASONING_EFFORT = _RM["effort"]
# never send a budget; see the note above REASONING_MODES
REASONING_BUDGET = -1

# Context is no longer user-tunable. 8192 is the practical ceiling on this card
# (measured: 12288 overflowed), so the server is launched at 8192 but the
# application budgets as if it had ~6K -- the extra headroom absorbs paging from
# other programs instead of eating the output reserve when the window fills.
CONTEXT_DEFAULT = 8192

MODELS = {
    "bonsai": {
        "label": "Bonsai 27B",
        "port": PORT,
        "model": r"D:\scripts\ai\models\Ternary-Bonsai-2.5-27B-PTQ1_0.gguf",
        # Native context is 262144, but 8K is the ceiling that actually works
        # here. Measured: 32K brought VRAM to 7,131 MiB used of 8,188 -- 121 MiB
        # free, and generation stalled. The cache itself was not the problem
        # (+570 MiB measured); a 27B ternary model plus compute buffers already
        # occupies ~6.5 GB before any context is allocated.
        "ctx": 8192,
        "vram_gb": 5.58,
        "suitable": "编码代理 / 工具调用",
        "extra": [
            # q4_0 rather than q8_0: the entry shipped with an empty extra list and
            # ran the cache at f16. At 8K the three options cost 0.57 / 0.31 /
            # 0.16 GB, and VRAM is the binding constraint on this card, so take
            # the smallest. Only 16 of 64 layers hold KV (full_attention_interval
            # = 4; the rest are Gated DeltaNet with fixed state), so the absolute
            # figures are small either way.
            "-ctk", "q4_0",
            "-ctv", "q4_0",
            # n-gram speculative decoding.
            #
            # Measured properly (alternating base/mod/base/mod, same prompts,
            # warmup discarded): 32.8 -> 33.9 tok/s overall, +3.3%.
            #
            # The first measurement claimed +13.7% with code at +70%, and that
            # number sat in this comment for weeks. It was wrong: the two runs
            # produced DIFFERENT OUTPUT -- the flagged run happened to emit 314
            # tokens of repetitive code against 228 for the baseline. n-gram hit
            # rate depends on how repetitive the output is, so that comparison
            # measured what the model chose to say, not whether the flag is faster.
            #
            # The corrected per-class picture is much less flattering:
            #   prose  33.1 -> 32.8  -0.7%
            #   code   33.2 -> 33.2  +0.2%
            #   repeat 31.7 -> 36.5  +15.5%   <- the only real gain
            #   list   33.2 -> 32.8  -1.2%
            #
            # So this is a win for repetitive output and noise everywhere else.
            # It stays enabled because it costs nothing when it does not hit, but
            # do not expect a general speedup -- only "repeat fixed format" tasks
            # benefit.
            #
            # Only this variant works: ngram-simple -1.8%, ngram-map-k -2.5%,
            # ngram-cache failed to start.
            #
            # Runtime only: no weights change, no effect on output quality.
            "--spec-type", "ngram-mod",
        ],
    },
    # Qwen4 ships as two files: the main weights and a 10.7 GB n-gram table
    # (engram). The engram is offloaded to host memory and read lazily from disk,
    # which is the only reason 8 GB of VRAM is enough at all.
    #
    # The sampling values are not optional for low-bit quants: Unsloth measured
    # UD-IQ2 and below looping without min-p and a presence penalty.
    "qwen4": {
        "label": "Qwen4 35B-A3B",
        "port": PORT,
        "model": r"D:\scripts\ai\models\qwen4-35b-a3b\Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
        # b13024 build: the prism binary cannot parse qwen4's vocabulary
        "bin": BIN_QWEN4,
        "ctx": 8192,
        "vram_gb": 11.06,
        "suitable": "通用 / 长上下文（慢，权重走磁盘）",
        "extra": [
            # Keep the MoE experts on the CPU side.
            #
            # Measured: without this, 6,122 MB RAM / 7,681 MiB VRAM / 3.9-4.8 tok/s
            # and 0.4 GB system memory free. With it, 2,693 MB / 2,830 MiB /
            # 9.3-21 tok/s and 8.4 GB free. Every number improved.
            #
            # Why: the experts become page-cache candidates, so the OS evicts them
            # under pressure and faults them back from SSD. VRAM that would have
            # held experts can instead hold attention weights and KV, which is
            # what decode actually waits on.
            "-cmoe",
            # read engram rows from disk on demand rather than keeping them
            # resident. Requires mmap; -lzm auto only applies to tensors over
            # 4 GiB, which the per-layer embedding table does not reach, so this
            # must be explicit.
            "-lzm", "on",
            "-ot", "per_layer_token_embd=CPU",
            "--load-mode", "mmap",
            # q8_0, not pq2_0m.
            #
            # pq2_0m exists only in the PrismML fork. It was verified working on
            # the prism binary with Bonsai, but this entry launches the b13024
            # mainline build, which has no such type -- passing it there fails.
            # Measured, not assumed: the b13024 binary has no pq2_0m symbol.
            "-ctk", "q8_0",
            "-ctv", "q8_0",
            "--min-p", "0.01",
            "--presence-penalty", "1.5",
            "--temp", "1.0",
            "--top-p", "0.95",
            "--top-k", "20",
        ],
    },
}

DEFAULT_KEY = "bonsai"


# ------------------------------------------------------------------ helpers
def _get(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def port_listening(port, timeout=0.25):
    """Cheap TCP probe. Milliseconds, unlike spawning PowerShell (~2 s)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex(("127.0.0.1", port)) == 0


def port_up(port, timeout=0.4):
    j = _get("http://127.0.0.1:%d/health" % port, timeout)
    return bool(j and j.get("status") == "ok")


def active_model():
    """Key of the resident model, or None.

    Identifies the process rather than the port. Both models share port 8090, so
    the old port-only test always returned the first entry in MODELS -- "bonsai"
    -- even when Qwen4 was serving. Callers use this to shape per-model request
    payloads, so a wrong answer is a wrong request: Qwen4 received Bonsai's
    thinking fields and rejected them with "Unexpected reasoning effort medium".
    """
    # resident_key() is defined further down but resolved at call time.
    return resident_key()


def save_active(key):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"active": key, "ts": time.time()}, f)


def read_active():
    if not os.path.exists(STATE_PATH):
        return None
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("active")
    except Exception:
        return None


_vram_cache = {"value": None, "ts": 0.0}
_VRAM_TTL = 3.0


def _vram_used_mib(timeout=3):
    """Read VRAM use, cached briefly.

    Spawning nvidia-smi takes 200-800 ms and can hang for seconds while a model
    is loading. The GUI asks for this on every repaint, so it is memoised.
    """
    now = time.time()
    if now - _vram_cache["ts"] < _VRAM_TTL and _vram_cache["value"] is not None:
        return _vram_cache["value"]
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=timeout,
            **_spawn_kwargs())
        v = (out.stdout or "").strip().splitlines()
        val = int(v[0].strip()) if v else None
        _vram_cache["value"] = val
        _vram_cache["ts"] = now
        return val
    except Exception:
        return _vram_cache["value"]


# ---------------------------------------------------------------- snapshot
_snapshot_lock = threading.Lock()
_snapshot = {"active": None, "models": [], "vram_used_mib": None}


def status_snapshot():
    """Cached, non-blocking view for UI repaints.

    Never probes ports or spawns nvidia-smi; reports whatever the last
    background refresh observed. Safe to call on every frame.
    """
    with _snapshot_lock:
        return dict(_snapshot)


def publish_snapshot():
    """Refresh the cached snapshot. Call from a worker thread, not the UI one."""
    try:
        st = status()
    except Exception:
        return status_snapshot()
    with _snapshot_lock:
        _snapshot.clear()
        _snapshot.update(st)
    return st


# ------------------------------------------------------------------ unload
def find_listener_pid(port):
    """Who owns `port`. Only worth the PowerShell round-trip when something is
    actually listening -- that check is done by the caller."""
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "(Get-NetTCPConnection -LocalPort %d -State Listen -ErrorAction "
             "SilentlyContinue).OwningProcess" % port],
            capture_output=True, text=True, timeout=20,
            **_spawn_kwargs())
        for x in (out.stdout or "").splitlines():
            x = x.strip()
            if x.isdigit():
                return int(x)
    except Exception:
        pass
    return None


def kill_port(port):
    """Kill whatever listens on `port`. Returns True when the port is free."""
    if not port_listening(port):
        return True

    pid = find_listener_pid(port)
    if pid:
        # only kill it if it really is a llama-server; anything else on this
        # port is not ours to touch
        try:
            q = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"ProcessId=%d\").Name" % pid],
                capture_output=True, text=True, timeout=15,
                **_spawn_kwargs())
            name = (q.stdout or "").strip()
            if name and name.lower() != "llama-server.exe":
                return False          # not ours
        except Exception:
            pass
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=15,
                           **_spawn_kwargs())
        except Exception:
            pass

    for _ in range(20):
        if not port_listening(port):
            return True
        time.sleep(0.25)
    return not port_listening(port)


def unload_all(keep_port=None):
    """Stop every model server except the one on keep_port.

    Two passes, and the second one matters:

      1. every port in MODELS
      2. every running llama-server process, by name

    Pass 2 exists because a server started by hand (or by start-qwen4.ps1) is
    not necessarily in MODELS. Missing it is not a slowdown on an 8 GB card: the
    previous model keeps its VRAM, the next load allocates on top of it, and the
    result is an OOM with two models half-resident. Killing by name is safe here
    because the name is specific -- `llama-server` -- and other processes on
    these ports are still protected by kill_port's own identity check.
    """
    stopped = []

    # pass 1: known ports
    for key, spec in MODELS.items():
        if spec["port"] == keep_port:
            continue
        if port_listening(spec["port"]):
            if kill_port(spec["port"]):
                stopped.append(key)

    # pass 2: anything else holding VRAM under the same binary name
    keep_pid = find_listener_pid(keep_port) if keep_port else 0
    try:
        q = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "Get-Process -Name llama-server -ErrorAction SilentlyContinue | "
             "ForEach-Object { $_.Id }"],
            capture_output=True, text=True, timeout=20, **_spawn_kwargs())
        pids = [int(x) for x in (q.stdout or "").split() if x.strip().isdigit()]
    except Exception:
        pids = []

    for pid in pids:
        if keep_pid and pid == keep_pid:
            continue
        try:
            os.kill(pid, 9)
        except Exception:
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, timeout=10, **_spawn_kwargs())
            except Exception:
                continue
        stopped.append("pid:%d" % pid)

    return stopped


def wait_for_release(baseline_used, timeout=6, settle=1.5):
    """Wait for an unload to actually release memory.

    Comparing free VRAM against the model's weight size can never be satisfied
    on a card where the desktop already holds ~1 GB; this measures whether usage
    has dropped or stopped dropping instead.
    """
    deadline = time.time() + timeout
    last = None
    stable = 0.0
    while time.time() < deadline:
        used = _vram_used_mib()
        if used is None:
            return True
        if baseline_used is not None and used < baseline_used - 256:
            return True
        if used == last:
            stable += 0.4
            if stable >= settle:
                return True
        else:
            stable = 0.0
            last = used
        time.sleep(0.4)
    return True


# -------------------------------------------------------------------- load
def load(key=DEFAULT_KEY, ctx=None, timeout=240, wait=True):
    """Start llama-server. Returns (ok, lines)."""
    spec = MODELS.get(key)
    if not spec:
        return False, ["未知模型: %s" % key]

    port = spec["port"]
    if port_up(port):
        return True, ["%s 已在 %d 端口运行" % (spec["label"], port)]

    if not os.path.isfile(spec["model"]):
        return False, ["模型文件缺失: %s" % spec["model"]]

    os.makedirs(LOGS, exist_ok=True)
    log = os.path.join(LOGS, "server-%s.log" % key)

    args = [
        "-m", spec["model"],
        "-ngl", "99",
        "-fa", "on",
        "-c", str(ctx or spec["ctx"]),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--no-warmup",
        "--alias", key,
        "--jinja",
        # lowest thinking level + zero thinking budget: the model answers
        # directly instead of spending the output window on a reasoning trace
        "--reasoning-effort", REASONING_EFFORT,
        "--reasoning-budget", str(REASONING_BUDGET),
    ]
    args += spec["extra"]

    try:
        with open(log, "w", encoding="utf-8") as lf, \
                open(log + ".err", "w", encoding="utf-8") as ef:
            # per-model binary: neither build runs both models, so the choice
            # of executable belongs to the model spec rather than being global
            exe = spec.get("bin") or BIN
            subprocess.Popen([exe] + args, stdout=lf, stderr=ef,
                             cwd=os.path.dirname(exe),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        return False, ["启动失败: %r" % e]

    lines = ["启动 %s（端口 %d，上下文 %d）" % (spec["label"], port, ctx or spec["ctx"])]
    if not wait:
        return True, lines

    deadline = time.time() + timeout
    interval = 0.2
    while time.time() < deadline:
        time.sleep(interval)
        if port_up(port, timeout=0.5):
            lines.append("  ✅ 就绪")
            save_active(key)
            return True, lines
        if interval < 1.0:
            interval = min(1.0, interval * 1.5)

    lines.append("  ❌ 超时未就绪，检查 %s" % log)
    return False, lines


# ------------------------------------------------------------------ switch
def switch(key=DEFAULT_KEY, ctx=None, verbose=True):
    """Evict the resident model, wait for VRAM, then load `key`."""
    if key not in MODELS:
        return False, ["未知模型: %s" % key]

    spec = MODELS[key]
    if active_model() == key:
        save_active(key)
        return True, ["%s 已经是当前模型" % spec["label"]]

    lines = []
    baseline_used = _vram_used_mib()

    stopped = unload_all(keep_port=spec["port"])
    if stopped:
        names = []
        for s in stopped:
            # pass 2 reports raw pids, pass 1 reports model keys
            names.append(MODELS[s]["label"] if s in MODELS else s)
        lines.append("卸载 %s ..." % ", ".join(names))

    wait_for_release(baseline_used)

    # Refuse to load on top of something we could not evict.
    #
    # Two distinct failures are guarded here:
    #   * a foreign process holds the port -- load() would return True and the
    #     harness would quietly talk to the wrong model
    #   * a llama-server survived eviction -- loading a second one on an 8 GB
    #     card means an OOM with two half-resident models
    if port_listening(spec["port"]):
        pid = find_listener_pid(spec["port"])
        owner = "?"
        try:
            q = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"ProcessId=%d\").Name" % pid],
                capture_output=True, text=True, timeout=15, **_spawn_kwargs())
            owner = (q.stdout or "").strip() or "?"
        except Exception:
            pass
        if owner.lower() == "llama-server.exe":
            lines.append(
                "端口 %d 仍被 llama-server (PID %s) 占用，拒绝再加载一个模型。"
                % (spec["port"], pid))
            lines.append("先执行 unload_all() 或手动结束该进程。")
        else:
            lines.append(
                "端口 %d 被非 llama-server 进程占用：%s (PID %s)。"
                % (spec["port"], owner, pid))
            lines.append("不会动它。换端口或先释放。")
        return False, lines

    ok, sub = load(key, ctx=ctx)
    lines.extend(sub)
    return ok, lines


def _listener_exe(port):
    """Executable path of the process listening on `port`, or None.

    Used to tell models apart on a shared port. Costs one PowerShell spawn, so
    callers should only reach for it when a port is actually listening.
    """
    pid = find_listener_pid(port)
    if not pid:
        return None, None
    try:
        q = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"ProcessId=%d\").ExecutablePath" % pid],
            capture_output=True, text=True, timeout=15, **_spawn_kwargs())
        exe = (q.stdout or "").strip()
        return pid, (exe or None)
    except Exception:
        return pid, None


# Resident-model lookups are expensive and called far more often than the state
# changes: port_up costs 422 ms when nothing is listening (connection timeout),
# and identifying the process spawns PowerShell (~1 s). on_send calls this on
# every message, so the user waited for it before their own text appeared.
#
# 1.5 s is short enough that a model switch is reflected almost immediately and
# long enough to collapse the burst of calls from a single UI action.
_RESIDENT_TTL = 1.5
_resident_cache = {"value": None, "ts": 0.0}


def _recorded_active():
    """The model key saved in active_model.json, without probing anything.

    Separated from active_model() so resident_key() can consult the recorded
    state without recursing back into itself.
    """
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        key = data.get("active")
        return key if key in MODELS else None
    except Exception:
        return None


def _invalidate_resident():
    _resident_cache["ts"] = 0.0


def resident_key(force=False):
    """Which model spec currently owns its port, or None.

    Falls back to the recorded active model when the process cannot be identified,
    because reporting nothing would make the idle manager skip a model that is in
    fact holding VRAM -- the exact case this whole mechanism exists to prevent.
    """
    # Group by port before probing. bonsai and qwen4 share 8090, and port_up
    # costs 422 ms when nothing is listening (connection timeout), so probing per
    # model paid that twice for a single answer.
    now = time.time()
    if not force and (now - _resident_cache["ts"]) < _RESIDENT_TTL:
        return _resident_cache["value"]

    seen_ports = {}
    for key, spec in MODELS.items():
        port = spec["port"]
        if port not in seen_ports:
            seen_ports[port] = port_up(port)
        if not seen_ports[port]:
            continue
        _pid, exe = _listener_exe(port)
        want = (spec.get("bin") or BIN)
        if exe and os.path.normcase(exe) == os.path.normcase(want):
            _resident_cache.update(value=key, ts=now)
            return key
        # could not read the path: trust the recorded state rather than guess
        if not exe:
            # do not call active_model() here -- it delegates back to this
            # function, which is what made status() pay for the probe twice
            rec = _recorded_active()
            result = rec if rec else key
            _resident_cache.update(value=result, ts=now)
            return result
        # a different build answered -- this spec is not the resident one
        continue
    _resident_cache.update(value=None, ts=now)
    return None


def status():
    # Resolve the resident model ONCE.
    #
    # active_model() delegates to resident_key(), so calling both meant the port
    # probe and the PowerShell lookup ran twice -- 1.7 s of an 1.87 s startup.
    resident = resident_key()
    active = resident

    rows = []
    for key, spec in MODELS.items():
        is_resident = (key == resident)
        rows.append({
            "key": key,
            "label": spec["label"],
            "port": spec["port"],
            "vram": spec["vram_gb"],
            "ctx": spec["ctx"],
            "suitable": spec["suitable"],
            # `loaded` follows the actual process, not the saved preference:
            # a stale active_model.json should not claim a model is up
            "loaded": is_resident,
            "running": is_resident,
        })
    return {"active": active, "models": rows, "vram_used_mib": _vram_used_mib()}


def thinking_payload(model_key=None):
    """Per-request thinking fields, shaped for the model that will receive them.

    Returns a dict to be merged into the chat-completions payload.

    Bonsai:  {"chat_template_kwargs": {"enable_thinking": bool, "reasoning_effort": str}}
    Qwen4:   {"reasoning_effort": "off" | "low" | "high" | "xhigh"}

    The split is not cosmetic. Qwen4's template raises "Unexpected reasoning
    effort medium" for the harness's default mode, and rejects
    enable_thinking+reasoning_effort when they disagree. Sending the Bonsai shape
    to Qwen4 produced an HTTP 500 that looked like a server fault.
    """
    mode = load_settings().get("reasoning_mode", REASONING_MODE)
    spec = REASONING_MODES.get(mode, REASONING_MODES["off"])

    key = model_key or active_model() or DEFAULT_KEY

    if key == "qwen4":
        effort = spec.get("qwen_effort", "off")
        if effort not in QWEN_EFFORTS:
            effort = "off"
        # top-level only: the template wants one field, and it must be a legal
        # value. enable_thinking would conflict when effort is "off".
        return {"reasoning_effort": effort}

    kw = {"enable_thinking": spec["enable_thinking"]}
    # reasoning_effort inside chat_template_kwargs is what distinguishes medium
    # from xhigh per request (the CLI flag only sets the template default).
    if spec["enable_thinking"]:
        kw["reasoning_effort"] = spec["effort"]
    return {"chat_template_kwargs": kw}


SETTINGS_PATH = os.path.join(BASE, "data", "settings.json")
# Context is fixed at launch and no longer user-facing, so it is not a setting.
# `profile` picks the scene budget shape (general | novel); it lives here so the
# choice survives restarts like the thinking level does.
DEFAULT_SETTINGS = {"reasoning_mode": REASONING_MODE,
                    "profile": "general",
                    # Step budget for one task. 0 means "use the default from
                    # core/steps.py" so a fresh install behaves as before this
                    # setting existed. Raising it is deliberate: a step costs
                    # 9-20 s on this card, so 60 steps of a stuck task is many
                    # minutes of waiting.
                    "max_steps": 0}


def load_settings():
    if not os.path.exists(SETTINGS_PATH):
        return dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        out = dict(DEFAULT_SETTINGS)
        out.update({k: v for k, v in d.items() if k in DEFAULT_SETTINGS})
        return out
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(**fields):
    d = load_settings()
    d.update({k: v for k, v in fields.items() if k in DEFAULT_SETTINGS})
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    with open(SETTINGS_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    return d


def base_url(key=None):
    """OpenAI-compatible base URL (only one model exists, so key is ignored)."""
    key = key or active_model() or DEFAULT_KEY
    spec = MODELS.get(key)
    if not spec:
        return None
    return "http://127.0.0.1:%d/v1" % spec["port"]


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"

    if cmd == "status":
        s = status()
        print("active : %s" % (s["active"] or "(none)"))
        if s["vram_used_mib"] is not None:
            print("vram   : %d MiB used / 8188 MiB" % s["vram_used_mib"])
        print("")
        for m in s["models"]:
            mark = "*" if m["loaded"] else " "
            print("%s %-20s :%d  %5.2f GB  ctx=%-5d  %s"
                  % (mark, m["label"], m["port"], m["vram"], m["ctx"], m["suitable"]))

    elif cmd == "switch":
        key = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_KEY
        ok, lines = switch(key)
        for ln in lines:
            print(ln)
        sys.exit(0 if ok else 1)

    elif cmd == "load":
        ok, lines = load(sys.argv[2] if len(sys.argv) > 2 else DEFAULT_KEY)
        for ln in lines:
            print(ln)
        sys.exit(0 if ok else 1)

    elif cmd == "unload":
        stopped = unload_all()
        print("已卸载: %s" % (", ".join(stopped) if stopped else "(无)"))

    elif cmd == "url":
        print(base_url())
