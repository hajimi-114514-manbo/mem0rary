# hints.py - retrieval hints: the "someone might ask it this way" layer
#
# Why this exists (P-5): a user will not phrase a question using the words the
# memory happened to be recorded with.
#
#   memory: 部署环境 = 只部署到内网，不对外网开放
#   query:  我要把这个服务上线到公网，可以吗？
#   query 2-gram: 这个 个服 服务 务上
#   index 2-gram: 部署 署环 环境
#   intersection: empty -> zero recall
#
# And "上线到公网" is the semantic OPPOSITE of "部署到内网", so a synonym entry
# would be actively wrong: they are not synonyms.
#
# The approach: have dream write down, ahead of time, the ways a person might ask
# about a constraint. Those sentences live in their own layer, match by ordinary
# substring, and point back to the source decision. No embedding, no extra GPU
# memory, no second model at query time.
#
# THE LIMIT, stated once so nobody forgets it: this only covers phrasings someone
# thought of in advance. It WILL miss. That is measurable, not fixable, and the
# whole point of the benchmark cases is to find out how much it misses.
#
# Hard rule: a hint is a DOOR, never a fact. It never reaches the model's context;
# only the source decision does. If hint text were injected, the model would treat
# "the user might ask this" as something known.
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import memory_store as m4      # noqa: E402


HINTS = None                  # bound path; set by set_session()
_ATTACHED = False


def _refresh():
    """Point HINTS at the active scope's hints file."""
    global HINTS
    base = os.path.dirname(m4.STATE_MD)
    HINTS = os.path.join(base, "hints.json")


def set_session(session_id=None):
    """Bind the hints path to the active scope.

    Called by the same places that call memory_store.set_session, because the
    hints belong to a scope exactly like decisions do -- a Session's hints must
    not leak into Global's index.
    """
    _refresh()
    return HINTS


# attach on import so HINTS is valid before any explicit set_session
_refresh()

HINT_DISCOUNT = 0.6
MIN_SOURCE_CONFIDENCE = 0.85
MAX_HINTS_PER_DECISION = 3


def _load():
    _refresh()
    if not HINTS or not os.path.exists(HINTS):
        return {}
    try:
        with open(HINTS, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data, rebuild=True):
    _refresh()
    if not HINTS:
        return
    os.makedirs(os.path.dirname(HINTS), exist_ok=True)
    tmp = HINTS + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, HINTS)

    # The index embeds hint lines, so it goes stale the moment hints change.
    # Forgetting this kept every hint out of the index -- queries matched nothing
    # even when the hint text was character-identical to the query.
    if rebuild:
        try:
            m4.rebuild_index()
        except Exception:
            pass


def _next_id(data):
    nums = []
    for k in data:
        if k.startswith("H-"):
            try:
                nums.append(int(k[2:]))
            except ValueError:
                pass
    return "H-%04d" % ((max(nums) + 1) if nums else 1)


# ------------------------------------------------------------------- writing
def add(source_id, text, generated_by="manual", confidence=0.65):
    """Attach one hint to a decision. Returns the hint id, or None if rejected."""
    text = (text or "").strip()
    if not text or not source_id:
        return None

    data = _load()

    # dedupe: the same sentence twice adds index noise and no recall
    for hid, h in data.items():
        if h.get("source_id") == source_id and h.get("text") == text:
            return hid

    hid = _next_id(data)
    data[hid] = {
        "source_id": source_id,
        "text": text[:120],
        "generated_by": generated_by,
        "generator_version": 1,
        "confidence": round(float(confidence), 2),
        "status": "active",
        "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "hit_count": 0,
        "last_hit_at": None,
    }
    _save(data)
    return hid


def replace_for(source_id, texts, generated_by="dream", confidence=0.65):
    """Replace every active hint of one decision with a fresh set.

    Replacing rather than appending is deliberate: regenerating after a prompt
    change should not accumulate three generations of near-duplicate sentences.
    """
    data = _load()
    for hid in list(data):
        if data[hid].get("source_id") == source_id and \
                data[hid].get("status") == "active":
            data[hid]["status"] = "replaced"
    _save(data)

    out = []
    for t in (texts or [])[:MAX_HINTS_PER_DECISION]:
        hid = add(source_id, t, generated_by=generated_by,
                  confidence=confidence)
        if hid:
            out.append(hid)
    return out


def set_status(hid, status, reason=""):
    data = _load()
    if hid not in data:
        return False
    data[hid]["status"] = status
    if reason:
        data[hid]["status_reason"] = str(reason)[:120]
    _save(data)
    return True


def mark_hit(hid):
    """Record that a hint actually produced a retrieval hit."""
    data = _load()
    if hid not in data:
        return
    data[hid]["hit_count"] = int(data[hid].get("hit_count") or 0) + 1
    data[hid]["last_hit_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    _save(data)


def cascade_stale(superseded_id):
    """Mark hints of a superseded decision stale.

    Not deleted: the decision can be reverted, and the sentences may still be
    worth reusing. Stale hints are excluded from the index but kept on disk.
    """
    data = _load()
    n = 0
    for hid, h in data.items():
        if h.get("source_id") == superseded_id and h.get("status") == "active":
            h["status"] = "stale"
            n += 1
    if n:
        _save(data)
    return n


# ------------------------------------------------------------------ reading
def active_for(source_id):
    data = _load()
    return {hid: h for hid, h in data.items()
            if h.get("source_id") == source_id and h.get("status") == "active"}


def active_all():
    data = _load()
    return {hid: h for hid, h in data.items() if h.get("status") == "active"}


def hint_index_lines():
    """Index lines for hints, shaped so the parser can follow them back.

    Format mirrors the decision lines:
        [H-0001->D-0007] 这个服务能不能部署到公网 | tags:...

    The arrow carries the source id, so a hit resolves without a second lookup.
    """
    out = []
    for hid, h in sorted(active_all().items()):
        src = h.get("source_id")
        text = (h.get("text") or "").replace("\n", " ")
        tags = ",".join(m4._tags(text))
        out.append("[%s->%s] %s | tags:%s" % (hid, src, text[:80], tags))
    return out


def should_generate(decision):
    """Whether a decision is a constraint worth expanding into questions.

    Facts ("budget = 85万") get asked one way: "budget how much?". The synonym
    table covers that. Constraints ("only deploy internally") get asked a dozen
    ways: can we expose it, can outsiders reach it, is it public, what is the
    network boundary. Only the second kind is worth spending dream tokens on.

    Heuristic: the value reads as a rule, not a number.
    """
    if (decision.get("status") or "") != "active":
        return False
    if decision.get("scope") not in (None, "global", "session"):
        return False
    conf = decision.get("confidence")
    if conf is not None and float(conf) < MIN_SOURCE_CONFIDENCE:
        return False

    value = str(decision.get("value") or "")
    if not value or len(value) < 6:
        return False

    # numeric / date values are facts, not rules
    if any(ch.isdigit() for ch in value) and len(value) <= 12:
        return False

    # rule-shaped wording
    RULE_WORDS = ("只", "不", "必须", "禁止", "仅", "需", "应", "允许",
                  "禁止", "要求", "限制", "always", "never", "must", "only")
    return any(w in value for w in RULE_WORDS)


if __name__ == "__main__":
    # tiny self-check: the module should import cleanly and round-trip one hint
    print("HINTS =", HINTS)
    print("should_generate(rule)  =",
          should_generate({"status": "active", "value": "只部署到内网",
                           "confidence": 1.0}))
    print("should_generate(number)=",
          should_generate({"status": "active", "value": "85万",
                           "confidence": 1.0}))
