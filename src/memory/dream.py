# dream.py - low-frequency offline consolidation for the 4K memory system
#
# Instead of compressing after every turn (which accumulates lossy errors),
# consolidation runs only when a batch of events has piled up. That single step
# is the ONLY lossy operation, and the raw event log stays on disk so a bad
# pass can be redone.
#
# Triggers (any of):
#   - N or more new events since the last dream
#   - idle for H hours with unprocessed events
#   - explicit --force
#
# Actions in one pass:
#   1. read unprocessed events
#   2. ask the model to extract new facts / decisions (conflicts -> supersede)
#   3. write them into L1 (decisions.json / facts.json)
#   4. rebuild index.md
#   5. mark the events as processed in a sidecar file (never delete events)
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memory_store as m4
import write_guard as wg

try:
    import model_manager as _mm
except Exception:
    _mm = None


def _thinking_payload():
    """Always suppress thinking here -- never follow the UI setting.

    dream needs a complete JSON document in one shot. A reasoning trace spends
    the output budget first, so the JSON arrives truncated and the whole pass is
    discarded (observed live: "[dream] 整理 27 条新事件块... 模型输出无法解析为
    JSON"; the same prompt with thinking off returned a valid 798-char document
    with 7 decisions at finish_reason=stop, using only 317 tokens).

    The UI's thinking level is a per-conversation preference; it must not leak
    into a background task whose entire correctness depends on emitting valid
    JSON.
    """
    return {"enable_thinking": False}

SERVER = os.environ.get("BONSAI_SERVER", "http://127.0.0.1:8090")
MODEL = "bonsai"

BASE = r"D:\Tools\bonsai-agent"
MEM = os.path.join(BASE, "data", "memory")
# Dream state lives INSIDE the active scope, not at a fixed root path.
#
# A single global cursor meant Session A consolidating 8 events would make Global
# (with 3 events) compute pending = 3 - 8 and treat all of its events as already
# processed. The values are read through functions so they follow whatever scope
# is currently bound.
def _dream_state_path():
    return os.path.join(os.path.dirname(m4.STATE_MD), "dream_state.json")


def _dream_log_path():
    return os.path.join(os.path.dirname(m4.STATE_MD), "dream_log.md")


# kept for callers that imported the constants directly; resolved on access
class _LazyPath:
    def __init__(self, fn):
        self._fn = fn

    def __str__(self):
        return self._fn()

    def __fspath__(self):
        return self._fn()


DREAM_STATE = _LazyPath(_dream_state_path)
DREAM_LOG = _LazyPath(_dream_log_path)

DEFAULT_TRIGGER_EVENTS = 8     # consolidate after this many new turns
DEFAULT_TRIGGER_HOURS = 6      # or after this much idle time with pending events

# ---------------------------------------------------------------- proposals
#
# Five outcomes for an extracted value. The classification is deterministic: it
# looks only at provenance and where the value appears in the event log, never at
# a second model opinion. The reviewer's point was that "differ => skip" makes the
# system deaf to real changes; the fix has to distinguish a stale replay from a
# legitimate update, and that decision must not be delegated back to the model.

# sentinel: the value could not be pinned to one dimension
AMBIGUOUS_POS = "~ambiguous"

ACTION_NEW = "new"            # nothing active for this key
ACTION_CONFIRM = "confirm"    # same value -- agreement, no new row
ACTION_UPDATE = "update"      # newer and authoritative -- supersede
ACTION_CONFLICT = "conflict"  # newer but unproven -- park for review
ACTION_IGNORE = "ignore"      # older than active -- the genuine replay case


def _build_event_seqs(raw_text, decisions):
    """Map (topic_key, value) -> the ordinal of the event where it appeared.

    Two corrections over the previous version:

    1. The key includes the topic_key, not just the value. Two unrelated
       dimensions can carry the same text ("100万" as a budget and as a
       valuation); keying on the value alone let one dimension's position be
       used to judge the other.

    2. Ordering prefers occurred_at when present, falling back to seq. seq is
       WRITE order, so a back-dated import gets a high seq even though the event
       happened earlier -- that would let a replayed old fact look newer than a
       fact recorded yesterday. occurred_at is the only field that means "when
       this actually happened".

    Keeps the earliest position per key: a value restated later must not look
    newer than it is.
    """
    events = m4.event_meta(raw_text)
    seqs = {}
    for ev in events:
        body = ev.get("body") or ""
        # occurred_at sorts lexicographically because it is ISO-8601; when absent
        # fall back to a synthetic ordering derived from seq
        pos = ev.get("occurred_at") or ("~%08d" % ev.get("seq", 0))
        for d in decisions:
            v = (d.get("value") or "").strip()
            if not v or v not in body:
                continue
            key = ((d.get("topic_key") or "").strip(), v)
            if key not in seqs or pos < seqs[key]:
                seqs[key] = pos

    # A value string can appear in a block that has nothing to do with the
    # dimension being classified ("100万" as a budget and as a valuation). When
    # two different keys resolve to the same position, the value alone cannot
    # tell them apart -- mark both as AMBIGUOUS so classification refuses to
    # guess rather than letting one dimension borrow the other's timestamp.
    by_pos = {}
    for k, pos in seqs.items():
        by_pos.setdefault(pos, []).append(k)
    for pos, keys in by_pos.items():
        values = {k[1] for k in keys}
        if len(keys) > 1 and len(values) == 1:
            for k in keys:
                seqs[k] = AMBIGUOUS_POS

    return seqs


def _classify_change(key, value, topic, event_seqs, processed, fresh_blocks,
                     source_type="dream"):
    """Decide what a dream extraction should do.

    Returns {action, reason, current}.

    `event_seqs` maps extracted values to the event ordinal where they appeared.
    The current active row's value is looked up the same way: if the incoming
    value sits at a LATER ordinal than the active one, the log itself proves the
    change is newer, and the update is safe. If it sits earlier, it is a replay
    and must not win.

    When the ordinal cannot be determined for either side, the caller gets
    `conflict` rather than a guess -- a human decides.
    """
    existing = m4.load_decisions()
    cur_id, cur = None, None
    for k, v in existing.items():
        if v.get("status") == "active" and \
                m4.normalize_topic_key(v.get("topic_key", "")) == key:
            cur_id, cur = k, v
            break

    if cur is None:
        return {"action": ACTION_NEW, "reason": "无现有记录", "current": None}

    cur_val = cur.get("value", "")
    if m4._same_value(cur_val, value):
        return {"action": ACTION_CONFIRM,
                "reason": "与现值一致", "current": cur_val}

    # --- both values differ: decide by position in the event log
    # key is (topic_key, value); fall back to the bare value so a caller that
    # built a value-only map still works
    sv = event_seqs.get((key, value)) or event_seqs.get(("dec", value))
    sc = event_seqs.get((key, cur_val)) or event_seqs.get(("dec", cur_val))

    # an ambiguous position proves nothing about ordering
    if sv == AMBIGUOUS_POS or sc == AMBIGUOUS_POS:
        return {"action": ACTION_CONFLICT,
                "reason": "同一数值出现在多个维度，无法确定次序",
                "current": cur_val}

    if sv is None:
        return {"action": ACTION_CONFLICT,
                "reason": "新值在事件流中未定位，无法判断新旧",
                "current": cur_val}

    # Authority is checked BEFORE the position comparison, so no branch can slip
    # past it.
    #
    # The previous version returned UPDATE directly when `sc is None` (the active
    # value could not be located in the log -- which happens after a history
    # migration, a format change, or for values that were only ever written
    # through the API). That bypassed AUTHORITY_THRESHOLD entirely: a dream
    # inference of 0.65 could overwrite an explicit_user value of 1.00 simply
    # because the old value had no anchor.
    new_conf = m4.source_confidence(source_type)
    cur_conf = float(cur.get("confidence") or m4.source_confidence(
        cur.get("source_type", "inferred")))
    strong_enough = (new_conf >= m4.AUTHORITY_THRESHOLD) or (new_conf >= cur_conf)

    if sc is None:
        # the active value has no event anchor: position proves nothing, so only
        # authority can justify the change
        if strong_enough:
            return {"action": ACTION_UPDATE,
                    "reason": "现值不在事件流中，新值位于 %s，来源 %s"
                              % (sv, source_type),
                    "current": cur_val}
        return {"action": ACTION_CONFLICT,
                "reason": "现值无事件锚点且新值来源较弱(%s %.2f < 现值 %.2f)"
                          % (source_type, new_conf, cur_conf),
                "current": cur_val}

    if sv > sc:
        if strong_enough:
            return {"action": ACTION_UPDATE,
                    "reason": "新值(%s)晚于现值(%s)，来源 %s"
                              % (sv, sc, source_type),
                    "current": cur_val}
        return {"action": ACTION_CONFLICT,
                "reason": "新值更晚但来源较弱(%s %.2f < 现值 %.2f)"
                          % (source_type, new_conf, cur_conf),
                "current": cur_val}

    if sv < sc:
        return {"action": ACTION_IGNORE,
                "reason": "新值(%s)早于现值(%s)，疑似旧事件重放"
                          % (sv, sc),
                "current": cur_val}

    return {"action": ACTION_CONFLICT,
            "reason": "同一位置出现两个不同值", "current": cur_val}


DREAM_PROMPT = """你是记忆整理器。任务分两步：提取新信息，然后给出合并建议（只建议，不执行）。

第一步 提取：从对话记录中提炼需要长期保留的信息。
- 粒度铁律：一条决策 = 一个 topic_key = 一个可独立覆盖的维度。
- 预算和交付日期是两条，不要合并。
- topic_key 格式 "主语.维度"，全小写，如 projectA.budget。
- 忽略寒暄、过程细节、已被推翻的中间结论。

第二步 合并建议：对比【现有活跃决策】和本次提取结果，找出可能重复或应合并的项。
- 只在 topic_key 相同、或 topic_key 不同但明显指同一维度时建议。
- 只建议，不要假设已经合并。

重要：只提取"当前仍然有效"的结论。如果对话里同一主题出现过多次（例如预算先 50 万后改成 60 万），
只保留最后的那个值，绝对不要把已被覆盖的旧值当作新信息提取出来。

第三步 检索线索：为「约束型」决策生成用户可能用来提问的问句。
- 只对规则/限制/偏好类做，不对数值/日期类做（"预算 85 万"问法有限）。
- 每条 2-3 句，必须用与原文【完全不同的措辞】，不要复述原文。
- 覆盖不同角度：能不能做、是否被允许、边界在哪、需要走什么流程。
- 用户不会用你存东西时的措辞来提问，这是这一步存在的全部理由。
- hints 里的 key 用 decisions 里的 topic_key。

输出严格 JSON，无解释无代码块：
{"decisions":[{"topic_key":"projectA.budget","topic":"项目A预算","value":"30万"}],
 "facts":[{"key":"名称","value":"内容"}],
 "state":{"task":"","next":""},
 "hints":[{"topic_key":"projectA.deploy","questions":["这个能对外访问吗？","外部用户能用吗？"]}],
 "merge_suggestions":[{"keep":"D-0003","drop":["D-0002"],"reason":"同为项目A预算维度"}]}

没有对应内容就给空数组。

=== 现有活跃决策 ===
"""


DREAM_TAIL = """
=== 对话记录 ===
"""


def load_dream_state():
    if not os.path.exists(DREAM_STATE):
        return {"processed_upto_event_count": 0, "last_dream_ts": 0}
    try:
        with open(DREAM_STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"processed_upto_event_count": 0, "last_dream_ts": 0}


def save_dream_state(st):
    os.makedirs(os.path.dirname(DREAM_STATE), exist_ok=True)
    with open(DREAM_STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def count_turns():
    """Count '## ...' turn headers across all event files."""
    n = 0
    if not os.path.isdir(m4.EVENTS_DIR):
        return 0
    for fn in os.listdir(m4.EVENTS_DIR):
        if fn.endswith(".md"):
            try:
                with open(os.path.join(m4.EVENTS_DIR, fn), encoding="utf-8") as f:
                    n += sum(1 for ln in f if ln.startswith("## "))
            except Exception:
                pass
    return n


def read_events_since(skip_turns, max_chars=6000, limit_blocks=None):
    """Read ONLY the turn blocks after the first `skip_turns` turns.

    Critical: re-reading already-consolidated history makes the model resurrect
    stale values and overwrite current ones. The cursor must slice the input,
    not just count it.
    """
    if not os.path.isdir(m4.EVENTS_DIR):
        return "", 0

    files = sorted(fn for fn in os.listdir(m4.EVENTS_DIR) if fn.endswith(".md"))
    all_blocks = []   # each element: (header_line, body_text)
    for fn in files:
        try:
            with open(os.path.join(m4.EVENTS_DIR, fn), encoding="utf-8") as f:
                content = f.read()
        except Exception:
            continue
        # split on '## ' headers, keep them
        parts = re.split(r"(?m)^(?=## )", content)
        for p_ in parts:
            if p_.startswith("## "):
                all_blocks.append(p_.rstrip())

    fresh = all_blocks[skip_turns:]
    if limit_blocks:
        fresh = fresh[:limit_blocks]

    # Only hand over blocks that fit COMPLETELY, and report the number actually
    # handed over.
    #
    # The previous version joined everything then cut the string at max_chars
    # while still returning len(fresh) -- the count before truncation. If ten
    # blocks were selected but only the first four fit, the cursor advanced ten
    # and blocks six through ten were never consolidated by any later run. That
    # is silent memory loss, and it only shows up once a batch is large enough to
    # overflow.
    taken = []
    used = 0
    for blk in fresh:
        cost = len(blk) + (2 if taken else 0)     # the join separator
        if taken and used + cost > max_chars:
            break                                  # stop; do NOT cut mid-block
        if not taken and cost > max_chars:
            # a single block larger than the budget: take it whole. Truncating it
            # would hide the tail from consolidation forever, and dropping it
            # would stall the cursor on the same block forever.
            taken.append(blk)
            used = cost
            break
        taken.append(blk)
        used += cost

    return "\n\n".join(taken), len(taken)


def call_model(prompt, max_tokens=2400):
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "你是记忆整理器，只输出 JSON。"},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.2,
        # thinking mode eats the whole token budget before emitting any JSON;
        # the consolidation task needs deterministic structured output instead
        "chat_template_kwargs": _thinking_payload(),
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        SERVER + "/v1/chat/completions",
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=600) as r:
        j = json.loads(r.read().decode("utf-8"))
    return (j["choices"][0]["message"].get("content") or "").strip()


def extract_json(text):
    """Pull the first {...} block out of a possibly chatty response."""
    if not text:
        return None
    # strip markdown fences if the model added them
    text = re.sub(r"```(?:json)?", "", text).replace("```", "").strip()
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                blob = text[start:i + 1]
                try:
                    return json.loads(blob)
                except Exception:
                    return None
    return None


def should_run(trigger_events, trigger_hours):
    st = load_dream_state()
    total = count_turns()
    pending = total - st.get("processed_upto_event_count", 0)
    if pending >= trigger_events:
        return True, "pending=%d >= %d" % (pending, trigger_events)

    idle_h = (time.time() - st.get("last_dream_ts", 0)) / 3600.0
    if pending > 0 and idle_h >= trigger_hours:
        return True, "idle=%.1fh >= %dh with %d pending" % (idle_h, trigger_hours, pending)
    return False, "pending=%d idle=%.1fh" % (pending, idle_h)


def run_dream(force=False, trigger_events=DEFAULT_TRIGGER_EVENTS,
              trigger_hours=DEFAULT_TRIGGER_HOURS, quiet=False):
    m4.ensure()

    if not force:
        ok, why = should_run(trigger_events, trigger_hours)
        if not ok:
            if not quiet:
                print("跳过（%s）" % why)
            return 0

    total = count_turns()
    st = load_dream_state()
    pending = total - st.get("processed_upto_event_count", 0)

    if pending <= 0 and not force:
        if not quiet:
            print("没有待整理的事件")
        return 0

    processed = st.get("processed_upto_event_count", 0)
    # Cap the batch: 30 blocks of history can demand more JSON than

    # max_tokens allows, and a truncated document is discarded wholesale.

    BATCH_BLOCKS = 10
    events, fresh_blocks = read_events_since(processed,

                                            limit_blocks=BATCH_BLOCKS)
    if fresh_blocks == 0:
        if not quiet:
            print("没有新的未整理事件（游标 %d，总量 %d）" % (processed, total))
        return 0
    if len(events.strip()) < 40:
        if not quiet:
            print("新事件内容太少（%d 块），跳过" % fresh_blocks)
        return 0

    if not quiet:
        print("[dream] 整理 %d 条新事件块（%d 字符，游标 %d -> %d）..."
              % (fresh_blocks, len(events), processed, processed + fresh_blocks))

    try:
        active_lines = []
        for k, v in sorted(m4.load_decisions().items()):
            if v.get("status") == "active":
                active_lines.append("%s | key:%s | %s = %s" % (
                    k, v.get("topic_key", "-"), v.get("topic", ""), v.get("value", "")))
        active_block = "\n".join(active_lines) if active_lines else "(无)"

        # L3 hand-off: strong entries get priority in the review list. Strength
        # is L1 (how often recalled); deciding that structure should change is
        # L3, and this is where that decision is actually made -- without this
        # wiring, L3 is just a statistics function and the model degrades to
        # two layers.
        promote = m4.promotion_candidates()
        if promote:
            by_id = {r["id"]: r for r in promote}
            marked = []
            for ln in (active_block or "").split("\n"):
                did = ln.split(" | ", 1)[0].strip()
                if did in by_id:
                    marked.append("%s   <-- 高权重(命中%d/验证%d)" % (
                        ln, by_id[did]["hit"], by_id[did]["verified"]))
                else:
                    marked.append(ln)
            active_block = "\n".join(marked)

        raw = call_model(DREAM_PROMPT + active_block + "\n" + DREAM_TAIL + events)
    except urllib.error.URLError as e:
        print("服务不可达:", e)
        return 1
    except Exception as e:
        print("调用失败:", repr(e))
        return 1

    parsed = extract_json(raw)
    if not parsed:
        print("模型输出无法解析为 JSON，原文前 300 字符：")
        print(raw[:300])
        # do NOT advance the cursor: next run retries with the same batch
        return 2

    new_dec = parsed.get("decisions") or []
    new_facts = parsed.get("facts") or []
    new_state = parsed.get("state") or {}
    new_hints = parsed.get("hints") or []

    # Where each extracted value sits in the consumed event text. This is what
    # turns "values differ" into "the new one is later" (a real update) or
    # "the new one is earlier" (a replay) without asking the model again.
    event_seqs = _build_event_seqs(events, new_dec)

    # Extraction writes go through the same guard as live tool calls. Without
    # this, a model that emits "预算30万；交付日期12月20日" writes a
    # multi-dimension decision straight into the store, and the whole
    # granularity invariant is bypassed on the one path that runs unattended.
    applied_d = []
    rejected_d = []
    skipped_d = []       # ignore: older than active
    confirmed_d = []     # same value as active
    conflicts_d = []     # parked for review
    for d in new_dec:
        topic = (d.get("topic") or "").strip()
        value = (d.get("value") or "").strip()
        tkey = (d.get("topic_key") or "").strip()
        if not topic or not value:
            continue

        verdict = wg.check(tkey, topic, value, m4.load_decisions())

        if verdict["verdict"] == "reject":
            segs = verdict.get("segments") or []
            if len(segs) >= 2:
                # retry: one decision per segment, key suffixed by index
                ok_any = False
                for i, seg in enumerate(segs, 1):
                    sub_key = "%s.%d" % (verdict.get("key") or tkey, i)
                    v2 = wg.check(sub_key, "%s(%d)" % (topic, i), seg,
                                  m4.load_decisions())
                    if v2["verdict"] in ("accept", "alias"):
                        did, sup = m4.write_decision(
                            "%s(%d)" % (topic, i), seg, topic_key=v2["key"])
                        applied_d.append((did, v2["key"], seg, sup))
                        ok_any = True
                if ok_any:
                    continue
            rejected_d.append((topic, value, verdict["reasons"]))
            continue

        if verdict["verdict"] == "review":
            wg.queue_review(tkey, topic, value, verdict["reasons"])
            rejected_d.append((topic, value, verdict["reasons"]))
            continue

        # ---- change proposal, not a blind skip ----------------------------
        #
        # The old rule was "incoming value differs from active -> skip". That
        # stopped old events from resurrecting superseded values, but it was deaf
        # to legitimate updates too: if the user raises a budget from 60万 to
        # 80万, the 80万 was thrown away exactly like a stale replay.
        #
        # Each extraction is now classified into one of five outcomes:
        #
        #   new       no active row       -> write
        #   confirm   same value          -> record agreement, no new row
        #   update    newer, authoritative-> write (supersedes the old one)
        #   conflict  newer but unproven  -> queue for review, change nothing
        #   ignore    older than active   -> drop silently (the real回退 case)
        #
        # "Authoritative" is decided deterministically from provenance and the
        # event's position in the log -- never by asking the model again.
        proposal = _classify_change(verdict["key"], value, topic,
                                    event_seqs, processed, fresh_blocks,
                                    source_type="dream")
        action = proposal["action"]

        if action == "new":
            did, superseded = m4.write_decision(
                topic, value, topic_key=verdict["key"],
                source_type="dream",
                memory_type=m4.infer_type(verdict["key"], topic, value),
                evidence="events up to block %d" % (processed + fresh_blocks))
            applied_d.append((did, verdict["key"], value, superseded))

        elif action == "confirm":
            confirmed_d.append((verdict["key"], value))

        elif action == "update":
            did, superseded = m4.write_decision(
                topic, value, topic_key=verdict["key"],
                source_type="dream",
                evidence="events up to block %d" % (processed + fresh_blocks))
            applied_d.append((did, verdict["key"], value, superseded))

        elif action == "conflict":
            # park it: a human decides whether this is a real change or a replay
            import write_guard as _wg
            _wg.queue_review(
                verdict["key"], topic, value,
                ["dream 变更提案：%s" % proposal["reason"]])
            conflicts_d.append((verdict["key"], value,
                                proposal.get("current"), proposal["reason"]))

        else:   # ignore
            skipped_d.append((verdict["key"], value,
                              proposal.get("current"), proposal["reason"]))

    suggestions = parsed.get("merge_suggestions") or []

    applied_f = []
    for fa in new_facts:
        k = (fa.get("key") or "").strip()
        v = (fa.get("value") or "").strip()
        if not k or not v:
            continue
        m4.write_fact(k, v, source_type="dream",
                      evidence="events up to block %d" % (processed + fresh_blocks))
        applied_f.append((k, v))

    # Attach retrieval hints to the matching decision.
    #
    # This is the P-5 layer: a user will not phrase a question with the words the
    # memory was recorded in, and some phrasings are semantic opposites ("上线到
    # 公网" vs "只部署内网") so a synonym entry would be wrong. Dream writes down
    # the likely questions ahead of time; they live in their own file, match by
    # ordinary substring, and only ever point AT a decision.
    applied_h = []
    try:
        import hints as _hints
        _hints.set_session(m4._ACTIVE_SESSION)
        for item in new_hints:
            tkey = (item.get("topic_key") or "").strip()
            qs = item.get("questions") or []
            if not tkey or not qs:
                continue
            norm = m4.normalize_topic_key(tkey)
            target_id = None
            for did_, row in m4.load_decisions().items():
                if row.get("status") != "active":
                    continue
                if m4.normalize_topic_key(row.get("topic_key", "")) == norm:
                    target_id = did_
                    break
            if not target_id:
                continue
            ids = _hints.replace_for(target_id, qs, generated_by="dream",
                                     confidence=0.65)
            if ids:
                applied_h.extend((target_id, hid) for hid in ids)
    except Exception:
        pass

    if new_state.get("task") or new_state.get("next"):
        m4.set_state(task=new_state.get("task"), nxt=new_state.get("next"))

    m4.rebuild_index()

    # advance the cursor and log the pass
    st["processed_upto_event_count"] = processed + fresh_blocks
    st["last_dream_ts"] = time.time()
    st["last_dream_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    save_dream_state(st)

    with open(DREAM_LOG, "a", encoding="utf-8") as f:
        f.write("\n## %s  整理 %d 轮\n" % (st["last_dream_at"], pending))
        for did, topic, value, sup in applied_d:
            extra = " (覆盖 %s)" % sup if sup else ""
            f.write("- 决策 %s: %s = %s%s\n" % (did, topic, value, extra))
        for key, val in confirmed_d:
            f.write("- 确认 %s = %s（与现值一致）\n" % (key, val))
        for key, val, keep, why in conflicts_d:
            f.write("- 待审 %s = %s（现值 %s，%s）\n" % (key, val, keep, why))
        for did_, hid in applied_h:
            f.write("- 线索 %s -> %s\n" % (hid, did_))
        for key, val, keep, why in skipped_d:
            f.write("- 跳过 %s = %s（现值 %s，%s）\n" % (key, val, keep, why))
        for topic, value, reasons in rejected_d:
            f.write("- 拒绝 %s = %s  [%s]\n"
                    % (topic, value, "; ".join(reasons)))
        for k, v in applied_f:
            f.write("- 事实 %s = %s\n" % (k, v[:60]))
        if suggestions:
            f.write("- 合并建议（未执行，需人工确认）:\n")
            for s in suggestions:
                f.write("    keep %s, drop %s — %s\n" % (
                    s.get("keep", "?"), ",".join(s.get("drop") or []),
                    s.get("reason", "")))
        f.write("- 处理 %d 块，游标 %d -> %d\n"
                % (fresh_blocks, processed, processed + fresh_blocks))

    if not quiet:
        print("[dream] 完成：新增 %d 条决策、%d 条事实" % (len(applied_d), len(applied_f)))
        for did, topic, value, sup in applied_d:
            print("  + %s %s = %s%s" % (did, topic, value,
                                        (" (覆盖 %s)" % sup) if sup else ""))
        for k, v in applied_f:
            print("  + 事实 %s = %s" % (k, v[:60]))
        if new_state:
            print("  + 状态卡: %s" % json.dumps(new_state, ensure_ascii=False))
        if suggestions:
            print("[dream] 合并建议 %d 条（仅建议，未执行）：" % len(suggestions))
            for s in suggestions:
                print("  keep %s ← drop %s   %s" % (
                    s.get("keep", "?"), ",".join(s.get("drop") or []),
                    s.get("reason", "")))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="run regardless of triggers")
    ap.add_argument("--events", type=int, default=DEFAULT_TRIGGER_EVENTS)
    ap.add_argument("--hours", type=int, default=DEFAULT_TRIGGER_HOURS)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--status", action="store_true", help="show trigger state only")
    args = ap.parse_args()

    if args.status:
        st = load_dream_state()
        total = count_turns()
        print("事件总数      : %d" % total)
        print("已整理到      : %d" % st.get("processed_upto_event_count", 0))
        print("待整理        : %d" % (total - st.get("processed_upto_event_count", 0)))
        print("上次整理      : %s" % st.get("last_dream_at", "从未"))
        ok, why = should_run(args.events, args.hours)
        print("现在该跑吗    : %s (%s)" % ("是" if ok else "否", why))
        return 0

    return run_dream(force=args.force, trigger_events=args.events,
                     trigger_hours=args.hours, quiet=args.quiet)


if __name__ == "__main__":
    sys.exit(main())
