# harness.py - a minimal coding-agent harness for Bonsai 27B on a 4K window
#
# What this is
#   A harness, not a website: it runs in the terminal, keeps a durable session
#   log on disk, and drives a tool loop. Every turn is resumable; nothing lives
#   only in memory.
#
# What it is not
#   Not an OpenAI-protocol shim (that was codex_adapter.py, which had to fight
#   Codex's Responses API). Here the tool contract is our own, so the whole
#   4K budget goes to the task instead of to protocol translation.
#
# Layout
#   src/core/session.py    append-only JSONL session log, resume by id
#   src/core/pruner.py     head/marker/tail truncation for tool output
#   src/memory/store.py    L0-L3 memory (state card, decisions, index, events)
#   src/tools/*.py         the tool implementations
#   data/sessions/         one .jsonl per session
#   data/memory/           durable memory shared across sessions
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "core"))
sys.path.insert(0, os.path.join(HERE, "memory"))
sys.path.insert(0, os.path.join(HERE, "tools"))

import session as sess_mod
import steps
import pruner
import memory_store as mstore
import tool_registry
import model_manager

BASE = os.path.dirname(HERE)
# The endpoint follows whichever model is resident, so switching models does not
# require editing config: model_manager owns the port mapping.
SERVICE = os.environ.get("BONSAI_SERVER", "")     # explicit override wins


def server_url():
    if SERVICE:
        return SERVICE.rstrip("/")
    url = model_manager.base_url()
    return url[:-3] if url else "http://127.0.0.1:8090"
MODEL = os.environ.get("BONSAI_MODEL", "bonsai")
# One source of truth: core/steps.py. It reads BONSAI_MAX_STEPS and clamps
# to a sane range. It used to be a literal here while the GUI had its own,
# so the env var only affected the CLI.
MAX_STEPS = steps.resolve()

# ---------------------------------------------------------------- system prompt
# Budget target: under 300 tokens. State and memory are injected separately, so
# this only describes behaviour and the tool contract.
SYSTEM_PROMPT = """你是本地编码代理，运行在 4K 窗口里。你没有自动记忆，只能靠注入的 [STATE] 和 [MEM] 保持连续。

工作方式：一次只做一步。需要动手就调用工具，不要先长篇解释。

规则：
1. 改文件前先 read_file，不要凭记忆改。
2. 命令失败先读错误输出再重试，不要盲目重试。
3. 跨轮指代只依据 [STATE]/[MEM]；没有就说"记忆里没有"，禁止编造。
4. 任务完成时调用 final_answer 提交结论。
5. 输出简短，中文，不复述注入内容。"""


# --------------------------------------------------------------------- model IO
def call_model(messages, tools=None, max_tokens=700):
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.4,
        # the thinking trace consumes the entire output budget before any answer
    }
    # model-shaped thinking fields: Bonsai nests them under chat_template_kwargs,
    # Qwen4 takes a top-level reasoning_effort whose legal set excludes "medium"
    payload.update(model_manager.thinking_payload())
    if tools:
        payload["tools"] = tools
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        server_url() + "/v1/chat/completions",
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))


def server_alive():
    try:
        with urllib.request.urlopen(server_url() + "/health", timeout=4) as r:
            return json.loads(r.read().decode("utf-8")).get("status") == "ok"
    except Exception:
        return False


# ------------------------------------------------------------------- harness
class Harness:
    def __init__(self, session_id=None, cwd=None, verbose=False):
        self.session = sess_mod.Session(session_id, cwd=cwd)
        self.cwd = self.session.cwd
        self.verbose = verbose
        self.tools = tool_registry.build(self.cwd)
        self.log = lambda *a: None
        if verbose:
            self.log = lambda *a: print(*a, flush=True)

    # --- context assembly
    def build_system(self, task):
        st = mstore.parse_state()
        state_line = "TASK: %s | DONE: %s | NEXT: %s" % (
            st["task"], st["done"], st["next"])

        # chunked recall: ONE consolidated block per entity, capped at 3 roots
        chunks = mstore.build_chunks(task)
        snippets = [c["text"] for c in chunks]

        parts = [SYSTEM_PROMPT, "[STATE] " + state_line]
        if snippets:
            parts.append("[MEM]\n" + "\n".join("· " + s for s in snippets))
        return "\n\n".join(parts)

    def build_messages(self, task):
        msgs = [{"role": "system", "content": self.build_system(task)}]
        # replay prior turns from the session log, capped for the 4K window
        msgs.extend(self.session.history_messages(max_turns=4))
        msgs.append({"role": "user", "content": task})
        return msgs

    # --- one task
    def run_task(self, task, max_steps=MAX_STEPS):
        mstore.ensure()
        # move finished work into DONE before starting a new task
        prev = mstore.parse_state()
        mstore.set_state(task=task[:120],
                         done=prev["done"] if prev["task"] != "idle" else prev["done"],
                         nxt="working")

        self.session.append("user", text=task)
        messages = self.build_messages(task)
        self.log("[context] system+history = %d messages, %d chars"
                 % (len(messages), sum(len(m.get("content") or "") for m in messages)))

        answer = ""
        steps = []
        for step in range(1, max_steps + 1):
            resp = call_model(messages, tools=tool_registry.schemas())
            msg = resp["choices"][0]["message"]
            calls = msg.get("tool_calls") or []

            if not calls:
                answer = (msg.get("content") or "").strip()
                self.session.append("assistant", text=answer, step=step,
                                    tool_calls=0)
                break

            messages.append(msg)
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"]["arguments"] or "{}")
                except Exception:
                    args = {}

                result, is_final, meta = tool_registry.execute(name, args, self.tools)
                pruned_text, changed, raw_id = pruner.prune_tool_result(
                    name, args, result)

                if self.verbose:
                    head = pruned_text if len(pruned_text) <= 100 else pruned_text[:100] + "..."
                    self.log("[step %d] %s -> %s" % (step, name, head))

                self.session.append(
                    "tool", step=step, name=name, args=args,
                    raw_id=raw_id, pruned=changed,
                    result_chars=len(result or ""),
                    result=pruned_text,
                )
                steps.append({"tool": name, "pruned": changed})

                messages.append({
                    "role": "tool",
                    "tool_call_id": c.get("id", ""),
                    "content": pruned_text,
                })

                if is_final:
                    answer = meta.get("text") or result
                    break

            if answer:
                break
        else:
            answer = "(达到最大步数 %d，未提交结论)" % max_steps
            self.session.append("assistant", text=answer, step=max_steps,
                                tool_calls=len(steps))

        # record the outcome
        if answer and not any(e.get("kind") == "assistant" and e.get("step") == max_steps
                              for e in self.session.of_kind("assistant")):
            self.session.append("assistant", text=answer)

        self.session.write_meta(task=task[:80], model=MODEL, cwd=self.cwd)
        mstore.append_event("**任务**：%s\n\n**结论**：%s" % (task, answer), role="agent")
        mstore.set_state(task=task[:120], done=answer[:120], nxt="wait for next task")
        return answer, steps


# ---------------------------------------------------------------------- main
def cmd_ask(args):
    h = Harness(session_id=args.session, cwd=args.cwd, verbose=args.verbose)
    answer, steps = h.run_task(args.task, max_steps=args.steps)
    print(answer)
    if args.verbose:
        print("\n[session %s, %d steps]" % (h.session.id, len(steps)))
    return 0


def cmd_chat(args):
    h = Harness(session_id=args.session, cwd=args.cwd, verbose=args.verbose)
    print("Bonsai 27B 本地代理  session=%s" % h.session.id)
    print("命令: /state /index /sessions /new /quit")
    while True:
        try:
            line = input("\n任务 > ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        if line in ("/quit", "/exit"):
            break
        if line == "/state":
            print(mstore.read_state())
            continue
        if line == "/index":
            p = mstore.INDEX_MD
            print(open(p, encoding="utf-8").read() if os.path.exists(p) else "(空)")
            continue
        if line == "/sessions":
            for r in sess_mod.list_sessions():
                print("  %-24s %s  %3d events  %s"
                      % (r["id"], r["when"], r["events"], r["first"]))
            continue
        if line == "/new":
            h = Harness(cwd=args.cwd, verbose=args.verbose)
            print("新会话: %s" % h.session.id)
            continue

        try:
            answer, _ = h.run_task(line, max_steps=args.steps)
            print("\n结论 > " + answer)
        except urllib.error.URLError as e:
            print("模型服务不可达:", e)
            break
        except Exception as e:
            print("错误:", repr(e))
    return 0


def cmd_sessions(args):
    rows = sess_mod.list_sessions(limit=args.limit)
    if not rows:
        print("(没有会话)")
        return 0
    for r in rows:
        print("  %-24s %s  %3d events  %s"
              % (r["id"], r["when"], r["events"], r["first"]))
    return 0


def cmd_replay(args):
    s = sess_mod.Session(args.session_id) if args.session_id else \
        sess_mod.Session(sess_mod.latest_session())
    print("session %s  (%d events)" % (s.id, len(s.events)))
    for e in s.events:
        k = e.get("kind")
        if k == "user":
            print("\n[%d] USER: %s" % (e["seq"], e.get("text", "")))
        elif k == "assistant":
            print("\n[%d] ASST: %s" % (e["seq"], e.get("text", "")))
        elif k == "tool":
            print("      tool: %s (%d chars%s)"
                  % (e.get("name"), e.get("result_chars", 0),
                     ", pruned" if e.get("pruned") else ""))
    return 0


def cmd_status(args):
    st = mstore.read_state()
    print("=== state card ===")
    print(st)
    s = pruner.stats()
    print("=== tool output store ===")
    print("  raw files: %d (%.1f KB)" % (s["raw_files"], s["raw_bytes"] / 1024))
    print("=== sessions ===")
    rows = sess_mod.list_sessions(limit=5)
    print("  %d recent" % len(rows))
    for r in rows:
        print("    %s  %s" % (r["id"], r["when"]))
    print("=== models ===")
    s = model_manager.status()
    print("  active: %s" % (s["active"] or "(none)"))
    if s["vram_used_mib"] is not None:
        print("  vram  : %d / 8188 MiB" % s["vram_used_mib"])
    for m in s["models"]:
        mark = "*" if m["loaded"] else " "
        print("  %s %-20s :%d  %5.2f GB  %s"
              % (mark, m["label"], m["port"], m["vram"], m["suitable"]))
    return 0


def main():
    ap = argparse.ArgumentParser(prog="harness")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ask = sub.add_parser("ask", help="run one task")
    p_ask.add_argument("task")
    p_ask.add_argument("--session", help="resume this session id")
    p_ask.add_argument("--cwd", help="working directory")
    p_ask.add_argument("--steps", type=int, default=MAX_STEPS)
    p_ask.add_argument("-v", "--verbose", action="store_true")
    p_ask.set_defaults(func=cmd_ask)

    p_chat = sub.add_parser("chat", help="interactive loop")
    p_chat.add_argument("--session")
    p_chat.add_argument("--cwd")
    p_chat.add_argument("--steps", type=int, default=MAX_STEPS)
    p_chat.add_argument("-v", "--verbose", action="store_true")
    p_chat.set_defaults(func=cmd_chat)

    p_s = sub.add_parser("sessions", help="list sessions")
    p_s.add_argument("--limit", type=int, default=20)
    p_s.set_defaults(func=cmd_sessions)

    p_r = sub.add_parser("replay", help="show a session log")
    p_r.add_argument("session_id", nargs="?")
    p_r.set_defaults(func=cmd_replay)

    p_st = sub.add_parser("status", help="system status")
    p_st.set_defaults(func=cmd_status)

    args = ap.parse_args()

    # Commands that must work without a resident model.
    #
    # The vision command is gone (removed 2026-12-04); OCR is now local RapidOCR and
    # does not need a chat server. status and memory remain model-free so the
    # harness is usable while nothing is loaded -- which matters more now that
    # switching models can take minutes.
    needs_chat = args.func in (cmd_ask, cmd_chat)
    if needs_chat and not server_alive():
        print("模型服务不可达：%s" % server_url(), file=sys.stderr)
        print("先运行 start_llama_server.ps1，或在 GUI 里点「加载」", file=sys.stderr)
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
