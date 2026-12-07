# control_api.py - HTTP control plane for the Bonsai harness
#
# Purpose: let an external agent (DSH) drive the harness completely instead of
# asking a human to click buttons. Every capability the GUI has is reachable
# here, plus a few the GUI does not expose.
#
# Design notes
#   * stdlib only. No Flask/FastAPI: this must run on a machine where adding
#     dependencies is friction, and the surface is small enough not to need them.
#   * Long work (a task, a model switch, a dream pass) returns a job id and is
#     polled, because a 27B model on this card takes 9-20 s per operation and
#     HTTP clients time out well before that.
#   * Single worker thread for model-touching jobs. Two concurrent switches would
#     race on the same VRAM budget and leave a half-loaded state.
#
# Endpoints
#   GET  /health                 liveness
#   GET  /status                 models, memory, sessions, tool store
#   GET  /models                 catalogue + residency
#   POST /models/switch {key}    evict then load  -> job
#   POST /models/unload          free all VRAM    -> job
#   POST /task {task,cwd?}       run the agent    -> job
#   (POST /vision was removed with the vision model on 2026-12-04)
#   POST /dream {force?}         consolidate     -> job
#   GET  /jobs                   all jobs
#   GET  /jobs/{id}              one job + result
#   DELETE /jobs/{id}            cancel
#   GET  /sessions               list session logs
#   GET  /sessions/{id}          full event log
#   GET  /memory/state           the state card
#   GET  /memory/decisions       active decisions
#   GET  /memory/search?q=       keyword retrieval
#   GET  /reviews                pending rejected writes
#   POST /memory/decision {topic,value,topic_key?}  write one
#   POST /memory/event {text}    append an event
import json
import os
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))   # ...\src
ROOT = os.path.dirname(HERE)                        # ...\bonsai-agent
for sub in ("core", "memory", "tools"):
    p = os.path.join(HERE, sub)                     # ...\src\core
    if p not in sys.path:
        sys.path.insert(0, p)

import session as sess_mod      # noqa: E402
import pruner                   # noqa: E402
import memory_store as mstore   # noqa: E402
import model_manager            # noqa: E402
import tool_registry
import toolargs
import steps
import activity            # noqa: E402

PORT = int(os.environ.get("BONSAI_CTL_PORT", "8099"))
HOST = "127.0.0.1"
LOG_PATH = os.path.join(ROOT, "logs", "control-api.log")

# ------------------------------------------------------------------ job store
class Job:
    def __init__(self, kind, params):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.params = params
        self.state = "queued"        # queued | running | done | error | cancelled
        self.result = None
        self.error = None
        self.created = time.time()
        self.started = None
        self.ended = None
        self.cancel_flag = False

    def to_dict(self, include_result=True):
        d = {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "params": self.params,
            "created": self.created,
            "started": self.started,
            "ended": self.ended,
            "elapsed": (self.ended or time.time()) - self.created,
        }
        if include_result:
            d["result"] = self.result
            d["error"] = self.error
        return d


_jobs = {}
_jobs_lock = threading.Lock()
# model-touching work is serialised: two loads would fight over one GPU
_model_lock = threading.Lock()


def new_job(kind, params, fn):
    job = Job(kind, params)
    with _jobs_lock:
        _jobs[job.id] = job

    def runner():
        job.state = "running"
        job.started = time.time()
        # Tell the GUI that someone is working, so its idle manager does not
        # unload the model out from under this job.
        try:
            activity.touch()
        except Exception:
            pass
        try:
            if job.cancel_flag:
                job.state = "cancelled"
                return
            with _model_lock:
                job.result = fn(job)
            job.state = "cancelled" if job.cancel_flag else "done"
        except Exception:
            job.error = traceback.format_exc(limit=8)
            job.state = "error"
        finally:
            job.ended = time.time()

    threading.Thread(target=runner, daemon=True).start()
    return job


# ------------------------------------------------------------------- actions
def do_switch(key):
    ok, lines = model_manager.switch(key)
    return {"ok": ok, "lines": lines, "active": model_manager.active_model()}


def do_unload():
    stopped = model_manager.unload_all()
    return {"ok": True, "stopped": stopped}


def do_task(job):
    """Run one agent task synchronously inside the job thread."""
    import urllib.error
    import urllib.request
    task = job.params.get("task") or ""
    cwd = job.params.get("cwd") or os.getcwd()
    # steps.resolve honours an explicit value, then BONSAI_MAX_STEPS, then 10.
    max_steps = steps.resolve(job.params.get("max_steps"))

    base = model_manager.base_url()
    if not base:
        # The check was here but the code went on to use `base` anyway, and the
        # result was a ConnectionRefusedError against the model port rather
        # than a message that says what to do.
        raise RuntimeError(
            '没有已加载的模型。先调 POST /models/switch {"key": "bonsai"}，'
            '或点 GUI 左侧的「加载」。')

    key = model_manager.active_model()
    sess = sess_mod.Session(job.params.get("session_id"), cwd=cwd)
    sess.append("user", text=task)

    st = mstore.parse_state()
    chunks = mstore.build_chunks(task)
    snippets = [c["text"] for c in chunks]

    system = [
        "你是本地编码代理，运行在 4K 窗口里。只依据注入的 [STATE]/[MEM] 保持连续。\n"
        "一次只做一步。需要动手就调用工具，不要先长篇解释。\n"
        "改文件前先 read_file。命令失败先读错误输出再重试。\n"
        "任务完成时调用 final_answer 提交结论。输出简短，中文。",
        "[STATE] TASK: %s | DONE: %s | NEXT: %s"
        % (st["task"], st["done"], st["next"]),
    ]
    if snippets:
        system.append("[MEM]\n" + "\n".join("· " + s for s in snippets))

    messages = [{"role": "system", "content": "\n\n".join(system)}]
    messages.extend(sess.history_messages(max_turns=4))
    messages.append({"role": "user", "content": task})

    tools = tool_registry.build(cwd)
    trace = []
    answer = ""
    # Groups the model has asked to expand during THIS task. Reset per task so
    # one task's needs do not leak into the next.
    _expanded = set()

    for step in range(1, max_steps + 1):
        if job.cancel_flag:
            break
        # Refresh the heartbeat on every step. A single touch at job start is
        # not enough: the file goes stale after 90 s, and a long task would let
        # the GUI's idle manager unload the model in the middle of it.
        try:
            activity.touch()
        except Exception:
            pass
        payload = {
            "model": key or "bonsai",
            "messages": messages,
            "max_tokens": 700,
            "temperature": 0.4,
            "tools": tool_registry.schemas(expanded=_expanded),
        }
        # model-shaped thinking fields: Bonsai nests them, Qwen4 wants a
        # top-level reasoning_effort and rejects "medium"
        payload.update(model_manager.thinking_payload())
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(base + "/chat/completions", data=data,
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                resp = json.loads(r.read().decode("utf-8"))
        except urllib.error.URLError as e:
            # The model server went away mid-task (idle unload, or a crash).
            # The raw ConnectionRefusedError says nothing about what to do.
            raise RuntimeError(
                "连不上模型服务（%s）。模型可能已被空闲卸载，"
                "重新 POST /models/switch 加载后再试。" % (e,)) from e

        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []

        # Repair the arguments before the message enters the history.
        #
        # The server re-parses tool_calls from the messages we send back, so a
        # malformed arguments string is fatal on the NEXT request. This path had
        # its own copy of the agent loop and never got the repair the GUI path
        # received, which is how a fix could work in the GUI and still be missing
        # here. The repair itself lives in core/toolargs.py so both paths share
        # one implementation.
        for _c in calls:
            _fn = _c.get("function") or {}
            _raw = _fn.get("arguments") or ""
            if not _raw:
                continue
            _fixed, _valid = toolargs.repair_arguments(_raw)
            if _valid and _fixed != _raw:
                _fn["arguments"] = _fixed
                _c["function"] = _fn

        if not calls:
            answer = (msg.get("content") or "").strip()
            sess.append("assistant", text=answer, step=step, tool_calls=0)
            break

        messages.append(msg)
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
            except Exception:
                args = {}

            # list_tools only changes which schemas ship on the next request.
            if name == "list_tools":
                text, group = tool_registry.expand(name, args, tools)
                if group:
                    _expanded.add(group)
                messages.append({"role": "tool",
                                 "tool_call_id": c.get("id", ""),
                                 "content": text or "错误"})
                continue
            result, is_final, meta = tool_registry.execute(name, args, tools)
            pruned_text, changed, raw_id = pruner.prune_tool_result(name, args, result)

            sess.append("tool", step=step, name=name, args=args,
                        raw_id=raw_id, pruned=changed,
                        result_chars=len(result or ""), result=pruned_text)
            trace.append({"step": step, "tool": name, "args": args,
                          "chars": len(result or ""), "pruned": changed})

            messages.append({"role": "tool",
                             "tool_call_id": c.get("id", ""),
                             "content": pruned_text})
            if is_final:
                answer = meta.get("text") or result
                break
        if answer:
            break
    else:
        answer = "（达到最大步数 %d）" % max_steps

    sess.write_meta(task=task[:80], model=key, cwd=cwd)
    mstore.append_event("**任务**：%s\n\n**结论**：%s" % (task, answer), role="agent")
    mstore.set_state(task=task[:120], done=answer[:120], nxt="wait for next task")

    # The job is done; let the GUI start counting idle again.
    try:
        activity.clear()
    except Exception:
        pass

    return {"answer": answer, "session_id": sess.id, "steps": trace,
            "cancelled": job.cancel_flag}


def do_dream(job):
    import io
    import contextlib
    import dream
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = dream.run_dream(force=bool(job.params.get("force")), quiet=False)
    return {"code": code, "output": buf.getvalue()}


# --------------------------------------------------------------------- status
def status():
    st = mstore.parse_state()
    ps = model_manager.status()
    pr = pruner.stats()
    return {
        "models": {
            "active": ps["active"],
            "vram_used_mib": ps["vram_used_mib"],
            "entries": ps["models"],
        },
        "memory": {
            "state": st,
            "active_decisions": len(mstore.active_decisions()),
        },
        "sessions": len(sess_mod.list_sessions(limit=999)),
        "tool_store": pr,
        "jobs": {
            "total": len(_jobs),
            "running": sum(1 for j in _jobs.values() if j.state == "running"),
        },
        "tools": [s["function"]["name"] for s in tool_registry.schemas()],
    }


# -------------------------------------------------------------------- handler
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _ok(self, obj, code=200):
        self._send(code, {"ok": True, "data": obj})

    def _err(self, msg, code=400):
        self._send(code, {"ok": False, "error": msg})

    # --- routing
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        q = parse_qs(u.query)

        try:
            if path == "/health":
                return self._ok({"status": "ok", "port": PORT})

            if path == "/status":
                return self._ok(status())

            if path == "/models":
                return self._ok(model_manager.status())

            if path == "/jobs":
                with _jobs_lock:
                    return self._ok([j.to_dict(include_result=False)
                                     for j in _jobs.values()])

            if path.startswith("/jobs/"):
                jid = path.split("/")[-1]
                with _jobs_lock:
                    job = _jobs.get(jid)
                if not job:
                    return self._err("job not found: %s" % jid, 404)
                return self._ok(job.to_dict())

            if path == "/sessions":
                return self._ok(sess_mod.list_sessions(limit=200))

            if path.startswith("/sessions/"):
                sid = path.split("/")[-1]
                s = sess_mod.Session(sid)
                if not s.events:
                    return self._err("session not found or empty: %s" % sid, 404)
                return self._ok({"id": s.id, "meta": s.read_meta(),
                                 "events": s.events})

            if path == "/memory/state":
                return self._ok({"raw": mstore.read_state(),
                                 "parsed": mstore.parse_state()})

            if path == "/memory/decisions":
                return self._ok([{"id": k, **v}
                                 for k, v in mstore.active_decisions()])

            if path == "/memory/search":
                query = (q.get("q") or [""])[0]
                if not query:
                    return self._err("missing q")
                return self._ok([{"score": h["score"],
                                  "snippet": mstore.resolve(h["line"])}
                                 for h in mstore.search(query)])

            if path == "/reviews":
                import write_guard as wg
                return self._ok(wg.list_reviews())

            return self._err("unknown endpoint: %s" % path, 404)
        except Exception:
            return self._err(traceback.format_exc(limit=6), 500)

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        body = self._body()

        try:
            if path == "/models/switch":
                key = body.get("key")
                if not key:
                    return self._err("missing key")
                if key not in model_manager.MODELS:
                    return self._err("unknown model: %s (have: %s)"
                                     % (key, ",".join(model_manager.MODELS)))
                job = new_job("switch", {"key": key}, lambda j: do_switch(key))
                return self._ok({"job": job.id}, 202)

            if path == "/models/unload":
                job = new_job("unload", {}, lambda j: do_unload())
                return self._ok({"job": job.id}, 202)

            if path == "/task":
                task = (body.get("task") or "").strip()
                if not task:
                    return self._err("missing task")
                params = {"task": task, "cwd": body.get("cwd"),
                          "session_id": body.get("session_id"),
                          "max_steps": body.get("max_steps")}
                job = new_job("task", params, do_task)
                return self._ok({"job": job.id}, 202)

            if path == "/dream":
                params = {"force": bool(body.get("force"))}
                job = new_job("dream", params, do_dream)
                return self._ok({"job": job.id}, 202)

            if path == "/memory/decision":
                topic = (body.get("topic") or "").strip()
                value = (body.get("value") or "").strip()
                if not topic or not value:
                    return self._err("need topic and value")
                import write_guard as wg
                v = wg.check(body.get("topic_key", ""), topic, value,
                             mstore.load_decisions())
                if v["verdict"] == "reject":
                    return self._err("rejected: %s" % "; ".join(v["reasons"]))
                did, sup = mstore.write_decision(topic, value,
                                                 topic_key=v["key"])
                return self._ok({"id": did, "superseded": sup,
                                 "verdict": v["verdict"], "key": v["key"]})

            if path == "/memory/event":
                text = (body.get("text") or "").strip()
                if not text:
                    return self._err("missing text")
                mstore.append_event(text, role=body.get("role", "external"))
                return self._ok({"appended": True})

            return self._err("unknown endpoint: %s" % path, 404)
        except Exception:
            return self._err(traceback.format_exc(limit=6), 500)

    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/")
        if path.startswith("/jobs/"):
            jid = path.split("/")[-1]
            with _jobs_lock:
                job = _jobs.get(jid)
            if not job:
                return self._err("job not found", 404)
            job.cancel_flag = True
            return self._ok({"cancelled": jid})
        return self._err("unknown endpoint", 404)


def main():
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    msg = "control api on http://%s:%d" % (HOST, PORT)
    print(msg, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
