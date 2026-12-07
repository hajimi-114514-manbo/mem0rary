# worker.py - run harness tasks off the UI thread
#
# Qt requires that no widget be touched outside the GUI thread. The agent loop
# takes seconds to minutes, so it runs in a QThread and reports back through
# signals. Cancellation is cooperative: the thread checks a flag between steps.
import time
import urllib.error
import json
import re
import threading
import os
import sys
import traceback

from PySide6.QtCore import QThread, Signal

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("core", "memory", "tools"):
    p = os.path.join(ROOT, sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import session as sess_mod      # noqa: E402
import pruner                   # noqa: E402
import memory_store as mstore
import narrative as nv_mod
import write_guard as wg_mod
import reader as reader_mod   # noqa: E402
import tool_registry            # noqa: E402
import model_manager
import perfmon            # noqa: E402
import profiles as profl        # noqa: E402


class ModelCallError(RuntimeError):
    """A model call failed in a way worth explaining rather than dumping."""


def _explain_http_error(code, detail):
    """Turn a server error body into one actionable sentence."""
    text = (detail or "").strip()
    # the server wraps its reason in a JSON envelope
    try:
        import json as _json
        obj = _json.loads(text)
        err = obj.get("error") or {}
        text = err.get("message") or text
    except Exception:
        pass

    low = text.lower()
    if "parse tool call" in low or "tool call argument" in low:
        return ("模型生成的工具参数不是合法 JSON，服务端拒绝执行。\n"
                "通常是命令里有引号或反斜杠没转义。\n"
                "可以重试，或把它拆成更简单的命令。\n\n服务端原文：%s"
                % text[:400])
    if "exceed" in low or "context" in low:
        return ("上下文超限，服务端拒绝请求。\n"
                "先精简对话或降低注入内容再试。\n\n服务端原文：%s" % text[:400])
    if code == 500:
        return "模型服务返回 500。\n\n服务端原文：%s" % (text[:400] or "(无内容)")
    return "模型服务返回 HTTP %s。\n\n服务端原文：%s" % (code, text[:400])


class TaskWorker(QThread):
    """One agent task, streamed back to the UI as it progresses."""

    status = Signal(str)          # short phase line
    thought = Signal(str)         # model prose (assistant text)
    delta = Signal(str)           # incremental token chunk (streaming)
    reasoning = Signal(str)       # incremental thinking chunk
    reasoning_done = Signal()     # thinking finished, collapse the block
    tool_start = Signal(str, str)  # name, args-json
    tool_done = Signal(str, str)   # name, result-preview
    finished_ok = Signal(str)      # final answer
    failed = Signal(str)           # error text
    # One terminal state per task, always emitted exactly once.
    #
    # Before this, success and failure each had a signal but cancellation only
    # emitted a status string, so the GUI had to infer "did it finish" from prose
    # in the status bar. Anything watching only finished_ok/failed saw a cancelled
    # task as still running forever.
    #   "ok" | "failed" | "cancelled"
    state = Signal(str)
    # question, options(json list), allow_free_text, request_id
    asked = Signal(str, str, bool, int)

    def __init__(self, task, session_id=None, cwd=None, max_steps=10,
                 model_key=None, parent=None, profile="general"):
        super().__init__(parent)
        self.task = task
        self.session_id = session_id
        self.cwd = cwd or os.getcwd()
        self.max_steps = max_steps
        self.model_key = model_key
        self.profile = profile
        self._stop = False
        self._ask_id = None
        self._state_sent = False

        # Blocking Q&A channel.
        #
        # The agent loop runs on this thread, so ask_user cannot show a dialog --
        # Qt widgets belong to the GUI thread. The tool call hands the question
        # here, this thread waits on an Event, and the GUI settles it from
        # answer_question().
        self._ask_seq = 0
        self._ask_event = None
        self._ask_answer = None
        self._ask_lock = threading.Lock()

    def _emit_state(self, value):
        """Emit the terminal state exactly once per task."""
        if getattr(self, "_state_sent", False):
            return
        self._state_sent = True
        self.state.emit(value)

    def cancel(self):
        """Request cancellation.

        Sets the flag AND wakes a blocked question. Without the wake-up, a task
        waiting for the user to answer stayed parked until its timeout even after
        the user pressed cancel -- the click looked ignored for up to a minute.
        """
        self._stop = True
        with self._ask_lock:
            ev = self._ask_event
            if ev is not None:
                self._ask_answer = None      # distinct from a typed answer
                ev.set()

    # --- helpers
    def _call_model(self, messages, model_index, max_tokens=700,
                    memory_tokens=None, retrieval_ms=None):
        """Stream one completion, reassembling it into the non-stream shape.

        Streaming matters for perceived latency: without it the window sits
        blank for the whole generation and then paints everything at once.
        Tool calls still need the complete object, so this accumulates the
        deltas and returns the same structure the caller already expects.
        """
        import urllib.request
        import urllib.error

        base = model_manager.base_url() or "http://127.0.0.1:8090/v1"
        key = model_manager.active_model()
        model_id = key if key else "bonsai"

        payload = {
            "model": model_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.4,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        # Thinking fields differ per model: Bonsai nests them under
        # chat_template_kwargs, Qwen4 takes a top-level reasoning_effort and
        # rejects the value "medium" outright. thinking_payload() returns the
        # right fragment for the active model, so merge rather than assign.
        payload.update(model_manager.thinking_payload())
        payload["tools"] = tool_registry.schemas()
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            base + "/chat/completions", data=data,
            headers={"Content-Type": "application/json; charset=utf-8",
                     "Accept": "text/event-stream"})

        timer = perfmon.RequestTimer(
            memory_tokens=memory_tokens,
            retrieval_ms=retrieval_ms,
            session_id=getattr(self, "session_id", None),
            profile=getattr(self, "profile", None),
        )

        content_parts = []
        reasoning_parts = []
        calls = {}          # index -> {"id","name","arguments"}
        usage = {}
        finish = None

        # A 500 here is usually the server rejecting the MODEL's output, not a
        # client fault: the most common cause is a tool call whose arguments are
        # not valid JSON (observed: curl command with an unclosed quote, "syntax
        # error at column 30, missing closing quote"). Left uncaught, that reaches
        # run() and the user sees a raw traceback for something recoverable.
        try:
            resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            raise ModelCallError(_explain_http_error(e.code, detail)) from e
        except Exception as e:
            raise ModelCallError("无法连接模型服务：%s" % e) from e

        with resp as r:
            for raw in r:
                line = raw.strip()
                if not line or not line.startswith(b"data:"):
                    continue
                body = line[5:].strip()
                if body == b"[DONE]":
                    break
                try:
                    chunk = json.loads(body.decode("utf-8"))
                except Exception:
                    continue

                if chunk.get("usage"):
                    usage = chunk["usage"]

                # timings is a TOP-LEVEL field of the final chunk, not inside
                # usage. Reading it from usage meant every record silently fell
                # back to client-derived timings, which is why the first real
                # measurements all reported source=derived despite the server
                # sending everything.
                if chunk.get("timings"):
                    usage = dict(usage)
                    usage["timings"] = chunk["timings"]

                # stamp the first visible token for TTFT
                if chunk.get("choices"):
                    for _c in chunk["choices"]:
                        _d = _c.get("delta") or {}
                        if (_d.get("content") or _d.get("reasoning_content")
                                or _d.get("tool_calls")):
                            timer.mark_first_token()
                            break

                choice = (chunk.get("choices") or [{}])[0]
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
                d = choice.get("delta") or {}

                piece = d.get("content")
                if piece:
                    if reasoning_parts and not content_parts:
                        # first answer token after a trace: close the thinking
                        # block so it auto-collapses without waiting for the end
                        self.reasoning_done.emit()
                    content_parts.append(piece)
                    self.delta.emit(piece)

                rc = d.get("reasoning_content")
                if rc:
                    reasoning_parts.append(rc)
                    self.reasoning.emit(rc)

                # tool calls arrive split across chunks: id/name once, then
                # argument fragments to be concatenated by index
                for tc in (d.get("tool_calls") or []):
                    idx = tc.get("index", 0)
                    slot = calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["arguments"] += fn["arguments"]

        if reasoning_parts and not content_parts:
            self.reasoning_done.emit()

        message = {"role": "assistant",
                   "content": "".join(content_parts) or None}
        if reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)
        if calls:
            message["tool_calls"] = [
                {"id": calls[i]["id"] or ("call_%d" % i),
                 "type": "function",
                 "function": {"name": calls[i]["name"],
                              "arguments": calls[i]["arguments"]}}
                for i in sorted(calls) if calls[i]["name"]
            ]

        # record this request before returning; a logging failure must never
        # break the request itself, so RequestTimer swallows its own errors
        self._last_perf = timer.finish(usage)

        resp = {"choices": [{"index": 0, "message": message,
                             "finish_reason": finish}],
                "usage": usage}

        try:
            pt = (usage or {}).get("prompt_tokens")
            if pt:
                mstore.note_context_usage(pt)
        except Exception:
            pass
        return resp

    # how many of the most recent tool results stay verbatim
    KEEP_FULL_TOOL_RESULTS = 2

    # hard ceiling: leave room for the reply, or the server answers HTTP 400
    CONTEXT_SAFE_TOKENS = 7200

    def _enforce_window(self, messages):
        """Drop the oldest tool results before a request that would overflow.

        The server rejected a real turn with
            "request (8777 tokens) exceeds the available context size (8192)"
        which arrives as an opaque HTTP 400. Checking here turns that into a
        graceful degradation: old tool output is the least valuable content, and
        its originals are already in events/.
        """
        for _ in range(20):
            size = sum(mstore.estimate_tokens(str(m.get("content") or ""))
                       for m in messages)
            if size <= self.CONTEXT_SAFE_TOKENS:
                return
            idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"
                   and not str(m.get("content", "")).startswith("[已归档")]
            if not idx:
                return
            i = idx[0]                     # oldest survives least
            content = messages[i].get("content") or ""
            messages[i] = {
                "role": "tool",
                "tool_call_id": messages[i].get("tool_call_id", ""),
                "content": "[已归档工具输出，%d 字符，原文见 events]" % len(content),
            }
            self.status.emit("上下文超限，已归档 %d 字符的工具输出" % len(content))

    @staticmethod
    def _escape_control_chars(text):
        """Escape raw newlines/tabs that appear INSIDE a JSON string value.

        JSON allows whitespace between tokens, so a newline between `,` and the
        next key is fine. A newline inside a string is not -- it must be written
        `\n`. The model writes long text (a list of word problems, a code block)
        with real line breaks in it, and the server rejects the whole request with
        "Invalid control character" at whatever line that happened on.

        This is deterministic, unlike the quote repair: there is no ambiguity
        about whether a newline inside a string is meant literally. Only positions
        where `in_str` is true are rewritten, so structure whitespace is preserved
        as written.

        Returns (text, changed).
        """
        out = []
        i = 0
        n = len(text)
        in_str = False
        esc = False
        changed = False

        while i < n:
            ch = text[i]
            if esc:
                out.append(ch)
                esc = False
                i += 1
                continue
            if ch == "\\":
                out.append(ch)
                esc = True
                i += 1
                continue
            if ch == '"':
                in_str = not in_str
                out.append(ch)
                i += 1
                continue
            if in_str:
                if ch == "\n":
                    out.append("\\n")
                    changed = True
                    i += 1
                    continue
                if ch == "\r":
                    # drop it: \r\n would otherwise become \n\n
                    i += 1
                    changed = True
                    continue
                if ch == "\t":
                    out.append("\\t")
                    changed = True
                    i += 1
                    continue
            out.append(ch)
            i += 1

        return "".join(out), changed

    @staticmethod
    def _escape_inner_quotes(text):
        """Escape bare double quotes that sit inside a JSON string value.

        A model writing `{"cmd": "print("hello")"}` produces text where the quote
        after `print(` closes the string early, so the object never terminates.
        The ambiguity is real -- that quote could be the value's end -- so this is
        a heuristic, not a parse. It treats a quote as the end of the value only
        when the next non-space character is `,` `}` `]` or `:`, which is the only
        position where a closing quote can legally appear.

        Returns the rewritten text; the caller must verify it parses before using
        it.
        """
        out = []
        in_str = False
        esc = False
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if esc:
                out.append(ch)
                esc = False
                i += 1
                continue
            if ch == "\\":
                out.append(ch)
                esc = True
                i += 1
                continue
            if ch == '"':
                if not in_str:
                    in_str = True
                    out.append(ch)
                    i += 1
                    continue
                rest = text[i + 1:].lstrip()
                if rest[:1] in (",", "}", "]", ":") or rest == "":
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
                i += 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    @staticmethod
    def _py_literal_to_json(text):
        """Rewrite a Python-style literal into JSON.

        The model sometimes writes `[{'role': 'user', 'content': '...'}]` -- valid
        Python, invalid JSON, because JSON requires double quotes. The server
        parses with nlohmann/json and rejects the whole call with HTTP 500, so the
        client never sees the tool_calls and cannot repair anything afterwards.

        This is a deterministic grammar rewrite, not a guess: unlike the
        unclosed-quote case, there is no ambiguity about where a string ends.
        The state machine only does three things:

          'x'          -> "x"      single-quoted string becomes double-quoted
          " inside 'x' -> \"       quotes inside a string are escaped
          \' inside 'x' -> '        Python escape that JSON spells as a bare quote

        Returns (text, changed). `changed` is False when the input already used
        double quotes, so a valid payload is never rewritten.
        """
        out = []
        i = 0
        n = len(text)
        changed = False
        in_str = False
        quote = None

        while i < n:
            ch = text[i]

            if in_str:
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if quote == "'" and nxt == "'":
                        # Python \' is a literal apostrophe; JSON needs no escape
                        out.append("'")
                        changed = True
                        i += 2
                        continue
                    out.append(ch)
                    out.append(nxt)
                    i += 2
                    continue
                if ch == quote:
                    in_str = False
                    out.append('"')
                    i += 1
                    continue
                if ch == '"':
                    out.append('\\"')
                    changed = True
                    i += 1
                    continue
                out.append(ch)
                i += 1
                continue

            if ch in ("'", '"'):
                in_str = True
                quote = ch
                if ch == "'":
                    changed = True
                out.append('"')
                i += 1
                continue

            out.append(ch)
            i += 1

        if not changed:
            return text, False

        result = "".join(out)
        for py, js in (("True", "true"), ("False", "false"), ("None", "null")):
            result = re.sub(r"\b%s\b" % py, js, result)
        return result, True

    @staticmethod
    def _parse_tool_args(raw):
        """Parse tool arguments, repairing the common failure first.

        Returns (args, error). The repair targets unescaped inner quotes, which
        is what actually appeared in the logs:
            "last read: '\"羽泽看穿爱音\\"我不会跑的\\"的不自信'"
        """
        try:
            return json.loads(raw), None
        except Exception as e:
            first_err = str(e)[:60]

        # Python literal -> JSON, before anything else. This covers the very
        # common "[{'role': 'user', ...}]" shape, which is a grammar difference
        # rather than corruption and can therefore be converted exactly.
        #
        # Called on the class, not on self: this is a @staticmethod, so `self` is
        # not in scope here. The first attempt used self._py_literal_to_json and
        # the NameError was swallowed by the except below, so the repair silently
        # never ran while every test still passed.
        try:
            converted, did = TaskWorker._py_literal_to_json(raw)
            if did:
                return json.loads(converted), None
        except Exception:
            pass

        text = raw.strip()
        # insert a backslash before quotes that sit inside a string value
        fixed, in_str, esc, out = False, False, False, []
        for i, ch in enumerate(text):
            if esc:
                out.append(ch)
                esc = False
                continue
            if ch == "\\":
                out.append(ch)
                esc = True
                continue
            if ch == '"':
                if not in_str:
                    in_str = True
                    out.append(ch)
                    continue
                # inside a string: a quote is legitimate only if the next
                # non-space char closes the value or ends the object
                rest = text[i + 1:].lstrip()
                if rest[:1] in (",", "}", "]", ":"):
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
                    fixed = True
                continue
            out.append(ch)

        if fixed:
            try:
                return json.loads("".join(out)), None
            except Exception:
                pass

        # last resort: salvage simple key:value pairs by regex
        try:
            import re as _re
            pairs = dict(_re.findall(
                r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*"([^"]*)"', text))
            if pairs:
                return pairs, first_err
        except Exception:
            pass
        return {}, first_err

    def chat_trace_append(self, name, raw_args, result):
        """Best-effort trace of a failed call; never raise from here."""
        try:
            if self.verbose:
                self.status.emit("工具 %s 参数异常" % name)
        except Exception:
            pass

    def answer_question(self, request_id, text):
        """Called from the GUI thread when the user answers (or dismisses).

        request_id was accepted but never checked, so a late answer to question A
        could satisfy question B: A times out, B is asked, then A's queued
        callback arrives and its text is handed to B. Verifying the id costs one
        comparison and removes the whole class of mix-up.
        """
        with self._ask_lock:
            if self._ask_event is None:
                return
            if request_id is not None and request_id != self._ask_id:
                return          # stale answer for a question already closed
            self._ask_answer = text
            self._ask_event.set()

    def _ask_blocking(self, question, options, allow_free, timeout):
        """Emit the question, then block this thread until it is answered.

        timeout guards against a GUI that never responds (window closed, widget
        in a bad state): the agent resumes with a "user did not answer" result
        rather than deadlocking the whole task.
        """
        with self._ask_lock:
            self._ask_seq += 1
            rid = self._ask_seq
            self._ask_id = rid            # what answer_question must match
            self._ask_answer = None
            self._ask_event = threading.Event()
            ev = self._ask_event

        self.asked.emit(question, json.dumps(options, ensure_ascii=False),
                        allow_free, rid)

        got = ev.wait(timeout)
        with self._ask_lock:
            answer = self._ask_answer
            self._ask_event = None
            self._ask_id = None
        if not got:
            self.status.emit("提问超时（%d 秒），继续执行" % timeout)
            return None
        return answer

    def _trim_tool_history(self, messages):
        """Collapse older tool results into stubs.

        Each read_long_text call returns a ~2500 token source block. Those stay
        in `messages` forever unless trimmed, so after three blocks the request
        alone exceeds the 8K window -- which is exactly the HTTP 400 seen live:
        "request (8777 tokens) exceeds the available context size (8192)".

        The content is NOT lost: every block was appended to events/ verbatim,
        and a stale block is not needed once the model has summarised it.
        """
        idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        if len(idx) <= self.KEEP_FULL_TOOL_RESULTS:
            return
        for i in idx[:-self.KEEP_FULL_TOOL_RESULTS]:
            content = messages[i].get("content") or ""
            if content.startswith("[已归档工具输出"):
                continue
            head = content.splitlines()[0][:60] if content else ""
            messages[i] = {
                "role": "tool",
                "tool_call_id": messages[i].get("tool_call_id", ""),
                "content": "[已归档工具输出，%d 字符，原文见 events] %s"
                           % (len(content), head),
            }

    def run(self):
        try:
            self._run()
        except ModelCallError as e:
            # already explained in plain language; a traceback here would bury it
            self.failed.emit(str(e))
            self._emit_state("failed")
        except Exception:
            self.failed.emit(traceback.format_exc(limit=6))
            self._emit_state("failed")
        finally:
            # release the session lock taken in _run(); leaving it held would
            # deadlock every later memory operation
            if getattr(self, "_session_locked", False):
                self._session_locked = False
                try:
                    mstore.set_session(None)
                except Exception:
                    pass
                try:
                    mstore._SESSION_LOCK.release()
                except Exception:
                    pass

    def _run(self):
        base = model_manager.base_url()
        if not base:
            self.failed.emit("没有已加载的模型。先在「模型」页切换一个。")
            self._emit_state("failed")
            return

        sess = sess_mod.Session(self.session_id, cwd=self.cwd)
        sess.append("user", text=self.task)

        # Scope task memory to this conversation.
        #
        # Everything the model recalls -- decisions, facts, the state card, the
        # narrative layer, the review queue, the reading cursor -- belongs to one
        # session. Without this, conclusions from an unrelated project leaked into
        # whatever was being worked on. Only tool-level knowledge (topic-key
        # normalisation, context pressure) stays global.
        sid = getattr(sess, "session_id", None) or self.session_id
        if sid:
            # Hold the session lock for the WHOLE turn, not just the binding call.
            #
            # The paths are module-level, so a sibling worker running another
            # session would otherwise rebind them mid-turn and this task would
            # start writing into the other session's directory. Four BgWorker
            # call sites plus SnapWorker can run concurrently with TaskWorker, so
            # this is not hypothetical.
            #
            # Re-acquiring is safe (RLock); every memory entry point takes the
            # same lock, so the guarantees compose.
            mstore._SESSION_LOCK.acquire()
            self._session_locked = True
            mstore.set_session(sid)
            nv_mod.set_session(sid)
            wg_mod.set_session(sid)
            try:
                reader_mod.set_session(sid)
            except Exception:
                pass

        st = mstore.parse_state()
        state_line = "TASK: %s | DONE: %s | NEXT: %s" % (
            st["task"], st["done"], st["next"])

        # resolve the scene profile first: it dictates how many chunks retrieval
        # may return and how much history to replay, so both depend on it
        prof = profl.resolve(self.profile, mstore.current_tier())

        # Read Session + Global. Session rows are more specific so they win ties;
        # a Global preference never outranks a concrete current-task instruction.
        _retrieval_t0 = time.perf_counter()
        chunks = mstore.build_scoped_chunks(
            self.task, session_id=sid, include_global=True,
            max_roots=prof["chunk_roots"])
        snippets = [c["text"] for c in chunks]

        # Standing preferences are injected unconditionally.
        #
        # They cannot come from relevance retrieval: "回答语言=默认中文" has no
        # lexical overlap with a task query, scores zero, and would never be
        # injected. The end-to-end test exposed this -- six cases passed while
        # the language preference was never retrieved once.
        pref_lines, pref_tokens = mstore.always_on_preferences(session_id=sid)
        # how much of the prompt the memory layer is responsible for -- the
        # review singled this out because without it you cannot tell whether
        # a slow request is the model or the injection
        _retrieval_ms = (time.perf_counter() - _retrieval_t0) * 1000.0
        _memory_tokens = mstore.estimate_tokens(
            "\n".join(snippets) + "\n".join(pref_lines or []))
        self._injected_ids = [i for c in chunks for i in c["ids"] if i.startswith("D-")]

        system_parts = [
            "你是本地编码代理，运行在 4K 窗口里。只依据注入的 [STATE]/[MEM] 保持连续。\n"
            "一次只做一步。需要动手就调用工具，不要先长篇解释。\n"
            "改文件前先 read_file。命令失败先读错误输出再重试。\n"
            # Tool arguments are serialised as JSON, so anything containing
            # quotes or newlines has to survive two layers of escaping. The hard
            # failure is the SERVER rejecting the call before the client sees it
            # (nlohmann/json parse_error, HTTP 500), which costs a whole turn and
            # cannot be repaired client-side.
            #
            # The instruction is now a concrete procedure rather than "be
            # careful", because a vague warning was measurably not enough: the
            # failure still happened whenever the model decided to write a
            # multi-line script inline.
            "写代码或长命令时，走这条路径，不要内联：\n"
            "  1. write_file 用 lines 数组（一行一个元素，不用写 \\n）保存 .py/.ps1\n"
            "  2. run_script 执行这个文件\n"
            "run_cmd 只用于单行短命令（上限 400 字符），超过会被拒绝。\n"
            "任务完成时调用 final_answer 提交结论。输出简短，中文。",
            "[STATE] " + state_line,
        ]
        if pref_lines:
            system_parts.append("[PREFS]\n" + "\n".join("· " + x for x in pref_lines))
        if snippets:
            system_parts.append("[MEM]\n" + "\n".join("· " + s for s in snippets))

        messages = [{"role": "system", "content": "\n\n".join(system_parts)}]
        # a novel read is a stream, so history_turns is 0 and the source block
        # replaces the conversation history entirely
        turns = prof["history_turns"]
        if turns:
            messages.extend(sess.history_messages(max_turns=turns))
        messages.append({"role": "user", "content": self.task})

        self.status.emit("已连接 %s" % base)

        tools = tool_registry.build(self.cwd)


        tools["ask"] = self._ask_blocking
        answer = ""

        for step in range(1, self.max_steps + 1):
            if self._stop:
                self.status.emit("已取消")
                self._emit_state("cancelled")
                return

            self.status.emit("第 %d 步：等待模型…" % step)
            self._enforce_window(messages)
            resp = self._call_model(
                messages, step,
                memory_tokens=_memory_tokens,
                retrieval_ms=_retrieval_ms)
            msg = resp["choices"][0]["message"]
            calls = msg.get("tool_calls") or []

            if not calls:
                answer = (msg.get("content") or "").strip()
                if answer:
                    self.thought.emit(answer)
                # the log write happens once after the loop, where both exits
                # (plain answer and final_answer tool) converge
                break

            # Repair every tool call's arguments BEFORE the message enters the
            # history.
            #
            # The server re-parses tool_calls from the messages we send back, so a
            # malformed arguments string is fatal on the NEXT request, not this
            # one. Verified directly: a history entry with
            #   {"cmd": "print("hello")"}
            # returns HTTP 500 from the server, while the escaped form returns 200.
            #
            # The repair used to run after this append and only on a local
            # variable, so the history kept the broken text and every subsequent
            # step in the same turn failed the same way.
            for c in calls:
                fn = c.get("function") or {}
                raw = fn.get("arguments") or ""
                if not raw:
                    continue
                # Three passes, cheapest and most certain first. Each is
                # accepted only if json.loads confirms the result, so a pass that
                # does not help can never make things worse.
                #
                #   1. raw newlines inside strings  (deterministic)
                #   2. Python literal -> JSON      (deterministic)
                #   3. bare inner quotes           (heuristic)
                # Each pass is applied in order, and every pass gets a chance
                # even when the one before it did not produce valid JSON on its
                # own. Requiring validity after each pass was wrong: the quote
                # pass alone still leaves raw newlines inside strings (invalid),
                # and it reports "no change" if run again, so the chain stopped
                # before the control-char pass could finish the job.
                #
                # Order matters: quotes are converted first so the control-char
                # pass can track string boundaries via double quotes only.
                fixed = raw
                for _pass in (
                    TaskWorker._py_literal_to_json,
                    TaskWorker._escape_control_chars,
                    TaskWorker._escape_inner_quotes,
                ):
                    try:
                        json.loads(fixed)
                        break                      # nothing left to fix
                    except Exception:
                        pass
                    try:
                        candidate, did = _pass(fixed)
                    except Exception:
                        continue
                    if did and candidate != fixed:
                        fixed = candidate
                try:
                    json.loads(fixed)
                except Exception:
                    fixed = raw          # nothing worked; keep the original
                if fixed != raw:
                    fn["arguments"] = fixed
                    c["function"] = fn
                    self.status.emit("已修复第 %d 步的工具参数转义" % step)

            messages.append(msg)
            for c in calls:
                if self._stop:
                    self.status.emit("已取消")
                    self._emit_state("cancelled")
                    return

                name = c["function"]["name"]
                raw_args = c["function"]["arguments"] or "{}"
                args, parse_err = self._parse_tool_args(raw_args)
                if parse_err:
                    # A malformed argument blob used to abort the whole turn.
                    # The usual cause is the model embedding a quote inside a
                    # JSON string ("羽泽看穿爱音"我不会跑的"的不自信") without
                    # escaping it. Recovering beats discarding the step.
                    self.status.emit("工具参数 JSON 异常，已尽力修复：%s" % parse_err)
                    result = ("错误：参数 JSON 解析失败（%s）。"
                              "请重新调用，字段值里不要包含未转义的引号。" % parse_err)
                    pruned_text, changed, raw_id = pruner.prune_tool_result(
                        name, {}, result)
                    self.chat_trace_append(name, raw_args, pruned_text)
                    messages.append({"role": "tool",
                                     "tool_call_id": c.get("id", ""),
                                     "content": pruned_text})
                    continue

                self.tool_start.emit(name, json.dumps(args, ensure_ascii=False))

                result, is_final, meta = tool_registry.execute(name, args, tools)

                # the model switched scene by calling read_long_text; adopt it
                # for the remaining steps of this turn without a restart
                if tools.get("profile") and tools["profile"] != self.profile:
                    self.profile = tools["profile"]
                    prof = profl.resolve(self.profile, mstore.current_tier())
                    self.status.emit("场景切换：%s · %s"
                                     % (self.profile, profl.describe(self.profile)))
                pruned_text, changed, raw_id = pruner.prune_tool_result(
                    name, args, result)

                # send the whole (already pruned) result: the view streams it in
                # progressively, so a 400-char cap here would make streaming
                # pointless -- the user would see a truncated card.
                self.tool_done.emit(name, pruned_text)

                sess.append("tool", step=step, name=name, args=args,
                            raw_id=raw_id, pruned=changed,
                            result_chars=len(result or ""), result=pruned_text)

                messages.append({"role": "tool",
                                 "tool_call_id": c.get("id", ""),
                                 "content": pruned_text})
                # tool output accumulates across rounds and is the main cause of
                # context overflow during long reads. Keep only the newest few
                # in full; older ones collapse to a one-line stub so the model
                # still sees that the call happened.
                self._trim_tool_history(messages)

                if is_final:
                    answer = meta.get("text") or result
                    break

            if answer:
                break
        else:
            answer = "（达到最大步数 %d）" % self.max_steps

        # One write for every exit path.
        #
        # The old code only appended here when the model answered directly. A turn
        # that finished through the final_answer tool broke out of the loop below
        # and skipped the append entirely, so the log kept the tool cards and lost
        # the answer: reopening the session showed a question and two tool results.
        if answer:
            try:
                sess.append("assistant", text=answer)
            except Exception:
                pass

        sess.write_meta(task=self.task[:80], model=model_manager.active_model(), cwd=self.cwd)
        mstore.append_event("**任务**：%s\n\n**结论**：%s" % (self.task, answer), role="agent")
        mstore.set_state(task=self.task[:120], done=answer[:120], nxt="wait for next task")

        self.finished_ok.emit(answer)
        self._emit_state("ok")
