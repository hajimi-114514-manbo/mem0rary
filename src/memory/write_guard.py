# write_guard.py - validation layer for autonomous decision writing
#
# Why this exists:
#   Once the model writes decisions on its own, two failure modes amplify fast:
#     1. topic fragmentation -- projectA.budget / project.a.budget / projA.budget
#        all meaning the same thing, each becoming its own row
#     2. granularity collapse -- one decision carrying several independent
#        dimensions ("预算30万；日期12月20日"), which cannot be partially
#        superseded later
#
#   Everything here is deterministic. No semantic guessing, no extra model calls.
#
# Verdicts:
#   accept  - key normalized, value single-dimension
#   alias   - key conceptually matches an existing one, remapped automatically
#   reject  - value bundles multiple dimensions, or key is unusable
#   review  - suspicious but not clearly wrong; queued instead of written
import json
import os
import re

BASE = r"D:\Tools\bonsai-agent"
MEM = os.path.join(BASE, "data", "memory")
ALIASES = os.path.join(MEM, "key_aliases.json")
REVIEWS = os.path.join(MEM, "pending_reviews.json")

# The review queue is per-session: a parked write belongs to the conversation
# whose guard rejected it. key_aliases stays GLOBAL -- it records how topic keys
# normalise, which is knowledge about the tool, not about the task.
_ACTIVE_SESSION = None


def set_session(session_id):
    """Redirect the review queue; leaves key_aliases shared on purpose."""
    global REVIEWS, _ACTIVE_SESSION
    _ACTIVE_SESSION = session_id or None
    if session_id:
        d = os.path.join(MEM, "sessions", session_id)
        os.makedirs(d, exist_ok=True)
        REVIEWS = os.path.join(d, "pending_reviews.json")
    else:
        REVIEWS = os.path.join(MEM, "pending_reviews.json")
    return REVIEWS


def active_session():
    return _ACTIVE_SESSION


# separators that usually indicate several assignments crammed into one value
MULTI_SEPARATORS = ["；", ";", "、"]

# a segment "looks like an assignment" if it carries a number, a date, or a unit
ASSIGN_HINT = re.compile(
    r"\d"                                  # any digit
    r"|万|亿|元|块|人民币|美元"              # money
    r"|[一二三四五六七八九十]+月"           # month in CJK
    r"|天|周|月|年|小时|分钟"               # time units
    r"|日|号",                             # day markers
)

KEY_RE = re.compile(r"^[a-z0-9]+(\.[a-z0-9]+)+$")


def ensure():
    os.makedirs(MEM, exist_ok=True)


def _load(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, data):
    ensure()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- key hygiene
def canonical_key(raw):
    """Normalize a topic_key into 'seg.seg' lowercase form.

    projectA.budget       -> projecta.budget
    project-a-budget      -> project.a.budget   (separators become dots)
    project__A..budget    -> project.a.budget
    """
    if not raw:
        return ""
    k = str(raw).strip().lower()
    k = re.sub(r"[\s\-_/]+", ".", k)
    k = re.sub(r"\.+", ".", k).strip(".")
    k = re.sub(r"[^a-z0-9.]", "", k)
    return k


def squash(key):
    """Remove separators entirely, for fragmentation detection."""
    return re.sub(r"[^a-z0-9]", "", key or "")


def resolve_alias(key, existing_keys):
    """Map a new key onto an existing one if they are the same thing.

    Two keys collapse to the same concept when their squashed forms are equal,
    e.g. projecta.budget vs project.a.budget -> 'projectabudget'.
    Returns (resolved_key, aliased_from or None).
    """
    aliases = _load(ALIASES, {})
    canon = canonical_key(key)

    # explicit alias table first
    if canon in aliases:
        target = aliases[canon]
        return target, canon if target != canon else None

    sq = squash(canon)
    if not sq:
        return canon, None

    for ek in existing_keys:
        if squash(ek) == sq and ek != canon:
            aliases[canon] = ek
            _save(ALIASES, aliases)
            # Audit trail. squash() ignoring separators is deterministic but
            # lossy: `ab.c` and `a.bc` both collapse to `abc`, so an automatic
            # merge can in principle join two unrelated keys. The merge itself
            # is not gated (that would make every write interactive), but it
            # must at least be reconstructable from the event log.
            _audit_alias(canon, ek)
            return ek, canon

    return canon, None


def _audit_alias(source, target):
    """Record an automatic key merge in the event log."""
    try:
        import memory_store as _ms
        _ms.append_event(
            "**key 自动归并**：`%s` → `%s`（squash 后相同）" % (source, target),
            role="alias")
    except Exception:
        # the alias table itself is the source of truth; the log is best effort
        pass


# --------------------------------------------------------- granularity check
def count_dimensions(value):
    """Count how many independent assignments a value seems to carry.

    "30万"                          -> 1
    "预算30万；交付日期12月20日"     -> 2
    "30万, 12月20日"                -> potentially 2
    """
    if not value:
        return 0
    v = str(value)
    for sep in MULTI_SEPARATORS:
        if sep in v:
            parts = [p.strip() for p in v.split(sep) if p.strip()]
            # only count segments that look like real assignments
            real = [p for p in parts if ASSIGN_HINT.search(p)]
            if len(real) >= 2:
                return len(real)
    return 1


def split_value(value):
    """Best-effort split of a multi-dimension value into its segments."""
    v = str(value)
    for sep in MULTI_SEPARATORS:
        if sep in v:
            parts = [p.strip() for p in v.split(sep) if p.strip()]
            if len(parts) >= 2:
                return parts
    return [v.strip()]


# ------------------------------------------------------------------- verdict
def check(topic_key, topic, value, existing_decisions):
    """Validate one autonomous write.

    existing_decisions: dict of id -> entry (from memory4k.load_decisions)

    Returns dict:
      {"verdict": "accept"|"alias"|"reject"|"review",
       "key": resolved_key,
       "reasons": [...],
       "segments": [...] (when reject due to granularity)}
    """
    reasons = []

    # --- key must be usable
    canon = canonical_key(topic_key)
    if not canon:
        return {
            "verdict": "reject",
            "key": "",
            "reasons": ["topic_key 为空或无法规范化，需要 主语.维度 格式"],
        }
    if "." not in canon:
        reasons.append("topic_key 缺少维度段（建议 主语.维度，如 projectA.budget）")

    # --- alias against existing active keys
    active_keys = [canonical_key(v.get("topic_key", ""))
                   for v in existing_decisions.values()
                   if v.get("status") == "active" and v.get("topic_key")]
    resolved, aliased = resolve_alias(canon, active_keys)
    if aliased:
        reasons.append("key 自动归并到已存在的 %s" % resolved)

    # --- granularity: the important one
    dims = count_dimensions(value)
    if dims >= 2:
        segs = split_value(value)
        return {
            "verdict": "reject",
            "key": resolved,
            "reasons": reasons + [
                "一条决策只能承载一个维度，当前值含 %d 个独立赋值：%s"
                % (dims, " / ".join(segs))
            ],
            "segments": segs,
        }

    # --- empty-ish values are suspicious
    if not str(value).strip():
        return {"verdict": "review", "key": resolved,
                "reasons": reasons + ["value 为空"]}

    if KEY_RE.match(resolved) and not reasons:
        return {"verdict": "accept", "key": resolved, "reasons": []}

    if not KEY_RE.match(resolved):
        reasons.append("规范化后的 key '%s' 不符合 a.b 形式" % resolved)
        return {"verdict": "review", "key": resolved, "reasons": reasons}

    return {"verdict": "accept", "key": resolved, "reasons": reasons}


# --------------------------------------------------------------- review queue
def queue_review(topic_key, topic, value, reasons):
    """Park a questionable write instead of applying it."""
    ensure()
    q = _load(REVIEWS, [])
    q.append({
        "topic_key": topic_key,
        "topic": topic,
        "value": value,
        "reasons": reasons,
        "ts": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M"),
    })
    _save(REVIEWS, q)
    return len(q)


def list_reviews():
    return _load(REVIEWS, [])


def clear_review(index):
    """Drop one entry without applying it (reject)."""
    q = _load(REVIEWS, [])
    if 0 <= index < len(q):
        gone = q.pop(index)
        _save(REVIEWS, q)
        return gone
    return None


def approve_review(index, topic_key=None, topic=None, value=None):
    """Apply a queued write, optionally after the user supplies a valid key.

    A parked entry is not necessarily wrong -- usually only its topic_key was
    unusable (`budget` has no dimension). Approving lets the user fix that one
    field and commit, instead of retyping the whole decision.

    Returns (result, error) where result is what write_decision returned.
    """
    import memory_store as m4

    q = _load(REVIEWS, [])
    if not (0 <= index < len(q)):
        return None, "索引越界"

    r = q[index]
    key = (topic_key or r.get("topic_key") or "").strip()
    tpc = (topic or r.get("topic") or "").strip()
    val = (value or r.get("value") or "").strip()

    if not tpc or not val:
        return None, "topic 或 value 为空"

    # re-validate: an approval must still satisfy the granularity rules,
    # otherwise the queue becomes a way to bypass the guard entirely
    verdict = check(key, tpc, val, m4.load_decisions())
    if verdict["verdict"] in ("reject", "review"):
        return None, "仍不合规：%s" % "; ".join(verdict["reasons"])

    # approved by a human, so this is as authoritative as a direct statement.
    # Marking it explicit_user lets a later dream extraction that disagrees go to
    # review instead of silently overwriting something the user confirmed.
    did, sup = m4.write_decision(tpc, val, topic_key=verdict["key"],
                                 source_type="explicit_user",
                                 memory_type=m4.infer_type(verdict["key"], tpc, val),
                                 evidence="approved from review queue")
    q.pop(index)
    _save(REVIEWS, q)
    return {"id": did, "superseded": sup, "key": verdict["key"]}, None


if __name__ == "__main__":
    import sys
    ensure()
    if len(sys.argv) < 2:
        print("usage: write_guard.py [keys|reviews|try <key> <value>]")
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "reviews":
        q = list_reviews()
        print("待审 %d 条" % len(q))
        for i, r in enumerate(q):
            print("  [%d] %s = %s" % (i, r.get("topic_key"), r.get("value")))
            for why in r.get("reasons", []):
                print("      -", why)
    elif cmd == "try" and len(sys.argv) >= 4:
        import memory4k as m4
        k = sys.argv[2]
        v = " ".join(sys.argv[3:])
        r = check(k, k, v, m4.load_decisions())
        print(json.dumps(r, ensure_ascii=False, indent=2))
    elif cmd == "keys":
        a = _load(ALIASES, {})
        print("别名表 %d 条" % len(a))
        for k, v in a.items():
            print("  %s -> %s" % (k, v))
