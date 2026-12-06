# memory_store.py - L0-L3 external memory for a 4K window
#
# Ported from the prototype at D:\scripts\ai\memory4k.py, with the data root
# moved into this project and the granularity rules kept intact.
#
# Layers
#   L0  data/memory/state.md        TASK / DONE / NEXT, three lines, key-value
#   L1  data/memory/decisions.json  one topic_key = one coverable dimension
#       data/memory/facts.json      stable facts
#   L2  data/memory/events/*.md     append-only evidence, never injected wholesale
#   L3  data/memory/index.md        one line per entry, keyword match only
#
# Rules that matter at 4K:
#   - supersede is a side effect of writing, not something the model must recall
#   - retrieval returns top-2 only, each snippet capped
#   - snippets sharing nothing with state+query are not injected at all
#     ("misses cost nothing" is the only sustainable illusion of unlimited memory)
import json
import os
import threading
import re
from datetime import datetime

try:
    import strength as _strength
except Exception:
    _strength = None

BASE = r"D:\Tools\bonsai-agent"
MEM = os.path.join(BASE, "data", "memory")

STATE_MD = os.path.join(MEM, "state.md")
DECISIONS = os.path.join(MEM, "decisions.json")
FACTS = os.path.join(MEM, "facts.json")
INDEX_MD = os.path.join(MEM, "index.md")
EVENTS_DIR = os.path.join(MEM, "events")

# ---------------------------------------------------------------- per-session
#
# Task memory is scoped to one conversation. Two sessions working on different
# projects must not see each other's conclusions: a decision like "projectA
# budget is 60万" is meaningless, and actively misleading, inside a session about
# a novel or a different codebase.
#
# What stays GLOBAL (see key_aliases and pressure below): anything that is
# knowledge about the TOOL rather than about the task --
#   * key_aliases.json : how topic keys normalise, reused across all sessions
#   * pressure.json    : how crowded the context window is, a property of the
#                        machine and the model, not of the conversation
#
# Scoping is done by rebinding module-level paths rather than threading a
# session id through 60+ call sites: the module has exactly one active session
# at a time because the worker runs one task per process turn.
_ACTIVE_SESSION = None
_ACTIVE_SCOPE = "session"     # session | global | project


def set_root(path):
    """Move the whole memory tree and refresh every derived path.

    Setting MEM directly used to be enough only if set_session() happened to be
    called afterwards -- the derived paths (DECISIONS, INDEX_MD, ...) were
    computed at import time or on the last set_session(). A test that assigned
    MEM and then queried saw the PREVIOUS directory's index, which is how a
    benchmark fixture silently read production data.
    """
    global MEM, _ACTIVE_SESSION
    MEM = path
    os.makedirs(MEM, exist_ok=True)
    _ACTIVE_SESSION = None
    return set_session(None)


def session_dir(session_id=None):
    """Directory for the active session, partitioned by model when possible.

    Memory is separated per model because a dream pass is model-driven: a low-bit
    model that misreads a table writes decisions a larger model would never write,
    and the next session would inherit them as established context. The two setups
    also carry different budgets (6K planned vs 1M native), so one tuning cannot
    serve both.

    Session meta has recorded `model` all along; this is the first code that reads
    it. When the meta is missing or unreadable the legacy path is used, so an old
    session stays reachable instead of appearing to vanish after the change.
    """
    sid = session_id or _ACTIVE_SESSION
    if not sid:
        return MEM                    # fall back to the legacy global location

    # Partitioned layout first, then the pre-partition location. Checking in this
    # order keeps existing conversations addressable while new ones get their own
    # per-model tree.
    try:
        import model_scope as _ms
        owner = _session_model(sid)
        if owner:
            found, how = _ms.resolve_session_dir(sid, model_id=owner,
                                                 meta_model=owner)
            if found:
                return found
            # first time we see this session for this model: give it a tree
            return _ms.ensure_session_dir(sid, owner)
        # unknown owner (no meta yet, nothing passed): stay on the legacy path so
        # a session created before partitioning -- or by a caller that has not
        # recorded its model yet -- remains reachable
        found, how = _ms.resolve_session_dir(sid)
        if found:
            return found
    except Exception:
        pass

    return os.path.join(MEM, "sessions", sid)


def _session_model(session_id):
    """Model that owns a session, from its .meta.json.

    Two places are checked because the two session stores evolved separately:
    data/sessions/<id>.meta.json is the harness log, data/memory/sessions/<id>/
    is the memory tree. Whichever exists wins; if neither, the caller falls back
    to the currently active model.
    """
    import json as _json

    candidates = [
        os.path.join(os.path.dirname(MEM), "sessions", session_id + ".meta.json"),
        os.path.join(MEM, "sessions", session_id + ".meta.json"),
    ]
    for p in candidates:
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                meta = _json.load(f)
            m = (meta.get("model") or "").strip()
            if m:
                return m
        except Exception:
            continue

    # No meta and no explicit owner: return None rather than guessing.
    #
    # Consulting model_manager here made session_dir() depend on which model
    # happened to be loaded, so the same session resolved to different directories
    # before and after a switch. Worse, it silently rerouted sessions that were
    # created without meta -- including fixtures and any caller that had not
    # written its meta yet -- into a partition the caller would never read back.
    return None


_SESSION_LOCK = threading.RLock()


class session_scope:
    """Bind the module paths to one session for the duration of a block.

    The paths are module-level, so two threads in different sessions would
    clobber each other: thread A calls set_session("A"), thread B calls
    set_session("B"), then A's write_decision() lands in B's directory.

    This is a real risk here because the app runs several workers at once
    (TaskWorker, four BgWorker call sites, SnapWorker). Serialising the whole
    memory access on a re-entrant lock costs nothing -- every operation is a
    small local file read/write -- and removes the race entirely.

    A proper fix is an instantiated MemoryStore carrying its own paths; that is a
    larger refactor of ~60 call sites. The lock gives the same guarantee for this
    codebase's access pattern (short, synchronous file operations) without
    touching the call sites.
    """

    def __init__(self, session_id):
        self._sid = session_id

    def __enter__(self):
        _SESSION_LOCK.acquire()
        set_session(self._sid)
        return self

    def __exit__(self, *exc):
        try:
            set_session(None)          # drop back to the neutral global paths
        finally:
            _SESSION_LOCK.release()
        return False


class MemoryStore:
    """One memory scope with its own paths.

    Why an instance rather than more module-level globals: the module currently
    keeps a single set of paths and rebinds them via set_session(). That works
    only because one scope is active at a time and the whole access is serialised
    under _SESSION_LOCK. Adding Global and Project on top would mean three
    mutable path sets and three chances to interleave -- the reviewer flagged
    exactly this.

    This class gives each scope its own object. It does NOT replace the module
    functions yet: those stay as a compatibility layer so the ~60 existing call
    sites keep working during the migration (milestone 2.1.0).

    `activate()` rebinds the module paths to this scope for the duration of a
    block, which is what the old set_session() did -- but now it is explicit and
    nests safely through the lock.
    """

    def __init__(self, scope="session", scope_id=None, root=None):
        self.scope = scope
        self.scope_id = scope_id
        self.root = root or MEM
        self._paths = self._compute_paths()

    def _compute_paths(self):
        if self.scope == "session":
            base = os.path.join(self.root, "sessions", self.scope_id or "")
        elif self.scope == "global":
            base = os.path.join(self.root, "global")
        elif self.scope == "project":
            base = os.path.join(self.root, "projects", self.scope_id or "")
        else:
            base = self.root
        return {
            "base": base,
            "state": os.path.join(base, "state.md"),
            "decisions": os.path.join(base, "decisions.json"),
            "facts": os.path.join(base, "facts.json"),
            "index": os.path.join(base, "index.md"),
            "events": os.path.join(base, "events"),
            "reviews": os.path.join(base, "pending_reviews.json"),
            "narrative": os.path.join(base, "narrative.md"),
            "entities": os.path.join(base, "entities.json"),
            "foreshadows": os.path.join(base, "foreshadows.json"),
            "cursor": os.path.join(base, "read_cursor.json"),
        }

    # ---- path accessors, so callers never touch module globals
    @property
    def base_dir(self):
        return self._paths["base"]

    def path(self, key):
        return self._paths.get(key)

    def ensure(self):
        os.makedirs(self._paths["base"], exist_ok=True)
        os.makedirs(self._paths["events"], exist_ok=True)

    def exists(self):
        return os.path.isdir(self._paths["base"])

    # ---- binding
    def activate(self):
        """Point the module-level functions at this scope.

        Returns a context manager so the binding is released even on exception.
        """
        return _ScopeBinding(self)

    def __repr__(self):
        return "<MemoryStore %s:%s>" % (self.scope, self.scope_id or "-")


class _ScopeBinding:
    """Rebind module paths to one MemoryStore, restoring on exit."""

    def __init__(self, store):
        self._store = store
        self._prev = None
        self._prev_scope = "session"

    def __enter__(self):
        global _ACTIVE_SESSION, STATE_MD, DECISIONS, FACTS, INDEX_MD, EVENTS_DIR
        global _ACTIVE_SCOPE
        _SESSION_LOCK.acquire()
        self._prev = (_ACTIVE_SESSION, STATE_MD, DECISIONS, FACTS,
                      INDEX_MD, EVENTS_DIR)
        # remember the scope explicitly; inferring it back from a path string is
        # fragile and wrong as soon as a directory name contains "global"
        self._prev_scope = _ACTIVE_SCOPE
        _ACTIVE_SESSION = self._store.scope_id
        _ACTIVE_SCOPE = self._store.scope
        STATE_MD = self._store.path("state")
        DECISIONS = self._store.path("decisions")
        FACTS = self._store.path("facts")
        INDEX_MD = self._store.path("index")
        EVENTS_DIR = self._store.path("events")
        self._store.ensure()
        return self._store

    def __exit__(self, *exc):
        global _ACTIVE_SESSION, STATE_MD, DECISIONS, FACTS, INDEX_MD, EVENTS_DIR
        global _ACTIVE_SCOPE
        (_ACTIVE_SESSION, STATE_MD, DECISIONS, FACTS,
         INDEX_MD, EVENTS_DIR) = self._prev
        _ACTIVE_SCOPE = self._prev_scope
        _SESSION_LOCK.release()
        return False


def get_store(scope="session", scope_id=None, root=None):
    """Factory: session / global / project."""
    return MemoryStore(scope=scope, scope_id=scope_id, root=root)


def set_session(session_id):
    """Point every task-memory path at one session's own directory.

    Returns the directory in use. Passing None restores the legacy global paths,
    which is what tools running outside a conversation (dream from the CLI,
    diagnostics) still expect.
    """
    global STATE_MD, DECISIONS, FACTS, INDEX_MD, EVENTS_DIR, _ACTIVE_SESSION
    global _ACTIVE_SCOPE
    _ACTIVE_SESSION = session_id or None
    _ACTIVE_SCOPE = "session"
    d = session_dir()
    os.makedirs(d, exist_ok=True)
    STATE_MD = os.path.join(d, "state.md")
    DECISIONS = os.path.join(d, "decisions.json")
    FACTS = os.path.join(d, "facts.json")
    INDEX_MD = os.path.join(d, "index.md")
    EVENTS_DIR = os.path.join(d, "events")
    return d


def active_session():
    return _ACTIVE_SESSION

TOP_K = 2
SNIPPET_CHAR_CAP = 300

DEFAULT_STATE = "TASK: idle\nDONE: none\nNEXT: wait for input\n"


def _atomic_write_json(path, data):
    """Write JSON via tmp + rename so an interrupted save cannot corrupt it.

    A direct open(path, "w") truncates the original before writing. If the
    process dies (Ctrl-C, OOM, crash) between those two moments the file is left
    empty or half-written, and decisions.json is the only copy of every decision
    ever recorded.

    os.replace is atomic on Windows for files on the same volume, so the old
    content survives until the new content is complete.
    """
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _atomic_write_text(path, text):
    """Same guarantee for the markdown files (state.md, index.md)."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def ensure():
    os.makedirs(MEM, exist_ok=True)
    os.makedirs(EVENTS_DIR, exist_ok=True)


# ============================================================ L0  state card
def read_state():
    ensure()
    if not os.path.exists(STATE_MD):
        write_state(DEFAULT_STATE)
        return DEFAULT_STATE
    with open(STATE_MD, "r", encoding="utf-8") as f:
        return f.read()


def write_state(text):
    ensure()
    _atomic_write_text(STATE_MD, text)


def parse_state(text=None):
    text = text if text is not None else read_state()
    out = {"task": "", "done": "", "next": ""}
    for ln in text.splitlines():
        m = re.match(r"^\s*(TASK|DONE|NEXT)\s*[:：]\s*(.*)$", ln, re.I)
        if m:
            out[m.group(1).lower()] = m.group(2).strip()
    return out


def _one_line(text, limit=120):
    """Collapse to a single line.

    A label like DONE must never contain a newline: parse_state reads one line
    per label, so an embedded newline silently truncates the value and spills
    the remainder into the card as orphan text.
    """
    if text is None:
        return ""
    s = str(text).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[:limit - 3] + "..."
    return s


def set_state(task=None, done=None, nxt=None):
    cur = parse_state()
    if task is not None:
        cur["task"] = task
    if done is not None:
        cur["done"] = done
    if nxt is not None:
        cur["next"] = nxt
    for k in list(cur.keys()):
        cur[k] = _one_line(cur[k])
    write_state("TASK: %s\nDONE: %s\nNEXT: %s\n"
                % (cur["task"], cur["done"], cur["next"]))
    return cur


# ======================================================= L1  decisions/facts
class MemoryCorruptError(RuntimeError):
    """A memory file exists but cannot be parsed.

    Raised instead of returning an empty dict, because the caller would treat {}
    as "no decisions yet" and the next save would overwrite the damaged file --
    destroying whatever could still have been recovered from it. Atomic writes
    protect against a half-written file; they cannot protect against reading a
    broken one as empty and writing that emptiness back.
    """


def load_decisions():
    ensure()
    if not os.path.exists(DECISIONS):
        return {}
    try:
        with open(DECISIONS, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("top-level JSON is not an object")
        return data
    except Exception as e:
        # quarantine a copy so the data is not lost when the user fixes things
        try:
            bak = DECISIONS + ".corrupt"
            import shutil as _sh
            _sh.copy2(DECISIONS, bak)
        except Exception:
            bak = "(备份失败)"
        raise MemoryCorruptError(
            "%s 无法解析：%s。原文件未被修改，副本在 %s"
            % (os.path.basename(DECISIONS), e, bak))


def save_decisions(data, rebuild=True):
    """Persist decisions, rebuilding the index by default.

    `rebuild=False` lets a caller that will touch several rows save once and
    rebuild once. The default path passes `data` straight through to
    rebuild_index so the file is not read back immediately after being written.
    """
    ensure()
    _atomic_write_json(DECISIONS, data)
    if rebuild:
        rebuild_index(decisions=data)


def next_id(data, prefix="D"):
    nums = [int(k[2:]) for k in data if re.match(r"^%s-\d+$" % prefix, k)]
    return "%s-%04d" % (prefix, (max(nums) + 1) if nums else 1)


def normalize_topic_key(key):
    if not key:
        return ""
    k = key.strip().lower()
    k = re.sub(r"[\s\-_/]+", ".", k)
    k = re.sub(r"\.+", ".", k).strip(".")
    return k


def _same_value(a, b):
    def norm(s):
        s = str(s or "").strip()
        s = re.sub(r"\s+", "", s)
        s = s.rstrip("。．.；;，,")
        return s.lower()
    return norm(a) == norm(b)


# --------------------------------------------------------------- provenance
#
# Why this exists: strength measures "how often this was recalled", not "how
# true it is". A value dreamed five times from stale context looks identical to
# one the user stated once. The two must be tracked separately -- the review made
# exactly this point.
#
# These weights are engineering parameters, not probabilities. They exist so that
# a conflict between an explicit user statement and a model inference resolves
# the same way every time, without asking a model to arbitrate.
SOURCE_WEIGHTS = {
    "explicit_user": 1.00,   # user said it directly
    "tool_read": 0.95,       # read from a file or command output
    "multi_evidence": 0.85,  # several independent events agree
    "dream": 0.65,           # extracted by the consolidation pass
    "inferred": 0.40,        # model's own conclusion
}

# Values at or above this are allowed to supersede an existing row on their own.
# Below it, a differing value goes to review instead of being applied.
AUTHORITY_THRESHOLD = 0.85


def source_confidence(source_type):
    return SOURCE_WEIGHTS.get(source_type, 0.40)


def write_decision(topic, value, supersedes=None, topic_key=None, event=None,
                   source_type="inferred", evidence=None, confidence=None,
                   memory_type=None):
    """Granularity rule: one topic_key = one coverable dimension.

    Supersede resolution is deterministic:
      1. explicit supersedes id
      2. same normalized topic_key among active entries
      3. same exact topic string among active entries
    """
    ensure()
    data = load_decisions()

    # ID prefix follows the active scope so a Global row is distinguishable from a
    # Session one on sight. scope_id still gets written into the record: the
    # prefix is a hint, not the source of truth for ownership.
    _scope = globals().get("_ACTIVE_SCOPE", "session") or "session"
    _prefix = {"global": "G", "project": "P"}.get(_scope, "D")
    did = next_id(data, _prefix)
    ts = datetime.now().strftime("%m-%d %H:%M")
    tkey = normalize_topic_key(topic_key) if topic_key else ""

    target = supersedes if (supersedes and supersedes in data
                            and data[supersedes].get("status") == "active") else None

    if not target and tkey:
        same = [(k, v) for k, v in data.items()
                if v.get("status") == "active"
                and normalize_topic_key(v.get("topic_key", "")) == tkey]
        if same:
            same.sort(key=lambda kv: kv[1].get("ts", ""))
            target = same[-1][0]

    if not target:
        same = [(k, v) for k, v in data.items()
                if v.get("status") == "active"
                and not v.get("topic_key")
                and v.get("topic") == topic]
        if same:
            same.sort(key=lambda kv: kv[1].get("ts", ""))
            target = same[-1][0]

    conf = source_confidence(source_type) if confidence is None else float(confidence)

    # unchanged value creates no new row -- but a higher-confidence source should
    # still upgrade the existing row's provenance. A dream extraction that later
    # gets confirmed by the user must not keep looking like a guess.
    if target and _same_value(data[target].get("value", ""), value):
        row = data[target]
        if source_type and conf > float(row.get("confidence") or 0):
            row["source_type"] = source_type
            row["confidence"] = round(conf, 2)
            row["last_verified_at"] = ts
            ev = row.setdefault("verified_by", [])
            if evidence and evidence not in ev:
                ev.append(str(evidence)[:80])
                row["verified_by"] = ev[-5:]
            save_decisions(data)
        return target, None

    mtype = memory_type or infer_type(tkey, topic, value)
    if mtype not in MEMORY_TYPES:
        mtype = TYPE_FACT

    entry = {"topic": topic, "value": value, "status": "active", "ts": ts,
             "source_type": source_type,
             "confidence": round(conf, 2),
             "memory_type": mtype,
             "verification_status": "unverified",
             "scope": _scope,
             "scope_id": _ACTIVE_SESSION or _scope,
             "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}
    if tkey:
        entry["topic_key"] = tkey
    if event:
        # event anchor: human memory indexes by event, and time is an attribute
        # derived from it. Keeping this on the decision lets retrieval match
        # "退款联调" instead of "Dec 4" -- the latter returns nothing useful.
        entry["event"] = str(event)[:60]
    if evidence:
        # the pointer back to L2. Without it a decision cannot be audited: you
        # can see the conclusion but not what it was drawn from.
        entry["evidence"] = str(evidence)[:120]
    if target:
        entry["supersedes"] = target
        data[target]["status"] = "superseded"
        data[target]["by"] = did
        entry["superseded_confidence"] = data[target].get("confidence")
    data[did] = entry
    # save_decisions rebuilds the index itself. The explicit rebuild that used to
    # follow was a duplicate -- two full scans per write, measured before removal.
    save_decisions(data)
    return did, target


def revert_decision(did, reason=""):
    """Withdraw a decision and restore whatever it superseded.

    The status machine had `reverted` but no defined transition into it, which
    left a hole: if D-0007 superseded D-0005 and D-0007 turned out to be wrong,
    marking D-0007 reverted left that dimension EMPTY, because the entry it
    displaced stayed superseded.

    Rule: reverting steps back exactly one link along the supersedes chain and
    re-activates the displaced entry, unless something else has since taken it
    over.
    """
    ensure()
    data = load_decisions()
    entry = data.get(did)
    if not entry:
        return None, "未找到 %s" % did
    if entry.get("status") != "active":
        return None, "%s 当前状态是 %s，只能回滚 active 的决策" % (
            did, entry.get("status"))

    ts = datetime.now().strftime("%m-%d %H:%M")
    entry["status"] = "reverted"
    entry["reverted_ts"] = ts
    if reason:
        entry["note"] = str(reason)[:120]

    restored = None
    prev_id = entry.get("supersedes")
    if prev_id and prev_id in data:
        prev = data[prev_id]
        # only revive it if nothing newer has claimed the same dimension
        later = [k for k, v in data.items()
                 if k != prev_id and v.get("status") == "active"
                 and normalize_topic_key(v.get("topic_key", ""))
                 == normalize_topic_key(prev.get("topic_key", ""))]
        if not later:
            prev["status"] = "active"
            prev.pop("by", None)
            prev["restored_ts"] = ts
            restored = prev_id

    save_decisions(data)
    return restored, None

def load_facts():
    ensure()
    if not os.path.exists(FACTS):
        return {}
    try:
        with open(FACTS, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("top-level JSON is not an object")
        return data
    except Exception as e:
        try:
            import shutil as _sh
            _sh.copy2(FACTS, FACTS + ".corrupt")
        except Exception:
            pass
        raise MemoryCorruptError(
            "%s 无法解析：%s。原文件未被修改" % (os.path.basename(FACTS), e))


def save_facts(data):
    ensure()
    _atomic_write_json(FACTS, data)
    rebuild_index()


FACT_HISTORY_MAX = 10


def write_fact(key, value, source=None, source_type="inferred",
               evidence=None):
    """Write one fact, keeping the old value in a history list.

    Decisions have a status machine (active / superseded / duplicate / reverted)
    so a correction leaves an audit trail. Facts previously had none: a wrong
    path or a stale version number could only be silently overwritten, which
    made fact corruption invisible even though the events log still held the
    original evidence.

    The history is deliberately shallow -- a list of previous values, not a
    status machine -- because facts do not compete the way decisions do. They
    are corrected, not superseded.
    """
    ensure()
    data = load_facts()
    ts = datetime.now().strftime("%m-%d %H:%M")
    prev = data.get(key)

    conf = source_confidence(source_type)
    entry = {"value": value, "ts": ts,
             "source_type": source_type,
             "confidence": round(conf, 2)}
    if evidence:
        entry["evidence"] = str(evidence)[:120]
    if prev:
        # only record a history step when the value actually changed
        if _same_value(prev.get("value", ""), value):
            # same value, stronger source: upgrade the provenance in place so a
            # user-confirmed fact stops looking like a dream inference
            if conf > float(prev.get("confidence") or 0):
                prev["source_type"] = source_type
                prev["confidence"] = round(conf, 2)
                prev["last_verified_at"] = ts
                save_facts(data)
            return key
        hist = list(prev.get("history") or [])
        hist.append({"value": prev.get("value", ""),
                     "ts": prev.get("ts", ""),
                     "replaced": ts,
                     "source_type": prev.get("source_type", "unknown"),
                     "confidence": prev.get("confidence")})
        entry["history"] = hist[-FACT_HISTORY_MAX:]
        if prev.get("verified"):
            entry["verified"] = prev.get("verified")
        if source:
            entry["source"] = str(source)[:60]

    data[key] = entry
    save_facts(data)
    return key


def fact_history(key):
    """Previous values for one fact, oldest first."""
    f = load_facts().get(key) or {}
    return list(f.get("history") or [])


def revert_fact(key, steps=1):
    """Step a fact back through its own history.

    Mirrors what reverted does for decisions: the correction is undoable without
    losing the fact that a wrong value was once published. Returns the restored
    value, or None when there is nothing to revert.
    """
    data = load_facts()
    entry = data.get(key)
    if not entry:
        return None
    hist = list(entry.get("history") or [])
    if len(hist) < steps:
        return None

    for _ in range(steps):
        last = hist.pop()
        entry["value"] = last.get("value", "")
        entry["ts"] = datetime.now().strftime("%m-%d %H:%M")
    if hist:
        entry["history"] = hist
    else:
        entry.pop("history", None)
    data[key] = entry
    save_facts(data)
    return entry["value"]


# ========================================================== L2  event log
# ------------------------------------------------------------------ event ids
#
# Events used to carry only "HH:MM", which is not enough to order two events in
# the same minute -- and dream needs ordering to tell a legitimate update from a
# stale replay. Block position was the previous stand-in, but it is a property of
# how the log happened to be chunked, not of when things happened.
#
# Every event now gets a monotonic sequence number and two timestamps:
#
#   occurred_at   when the thing actually happened (caller-supplied if known)
#   recorded_at   when this process wrote the line
#
# They differ for replayed or back-dated content, and dream must compare
# occurred_at -- a late-recorded old event must not win over an early-recorded new
# one.
_SEQ_FILE = "_seq.txt"


def _next_seq():
    """Monotonic per-session event counter, persisted across runs."""
    ensure()
    path = os.path.join(os.path.dirname(EVENTS_DIR), _SEQ_FILE)
    cur = 0
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                cur = int(f.read().strip() or 0)
    except Exception:
        cur = 0
    nxt = cur + 1
    try:
        _atomic_write_text(path, str(nxt))
    except Exception:
        pass
    return nxt


def append_event(text, role="turn", day=None, occurred_at=None):
    """Append one event with an id and both timestamps.

    The header stays human-readable (`## 21:30 turn #42`) so the file can still
    be read and grepped by hand; the machine-readable ordering lives in the seq.
    """
    ensure()
    now = datetime.now()
    day = day or now.strftime("%Y-%m-%d")
    path = os.path.join(EVENTS_DIR, day + ".md")
    stamp = now.strftime("%H:%M")
    seq = _next_seq()

    # occurred_at defaults to now; callers that replay or back-date pass their own
    occ = (occurred_at or now.strftime("%Y-%m-%dT%H:%M:%S"))
    rec = now.strftime("%Y-%m-%dT%H:%M:%S")

    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write("\n## %s %s #%d\n" % (stamp, role, seq))
        f.write("<!-- occurred_at=%s recorded_at=%s -->\n" % (occ, rec))
        f.write("%s\n" % text.strip())
    return path


def event_meta(text):
    """Parse events into an ordered list of {seq, time, role, occurred_at, body}.

    Handles BOTH header formats, because existing logs predate the seq change:

        ## 21:56 user #5          <- current
        ## 21:56 user             <- legacy, no seq

    Legacy events get a synthetic seq derived from their position. Without this,
    history before the upgrade parses to zero events and dream silently treats the
    whole back catalogue as having no ordering information.
    """
    import re as _re
    out = []

    # Parse headers of BOTH shapes in a single pass.
    #
    # Splitting by one pattern at a time loses data in a mixed file: a log that
    # has legacy events followed by seq-tagged ones would parse to only the
    # tagged subset (verified -- a mixed fixture returned 1 event instead of 2).
    # Files written before the seq upgrade and files written after can coexist
    # within the same day, so this must be one pass.
    header = _re.compile(r"^## (\d{2}:\d{2}) (\w+)(?: #(\d+))?\s*$", _re.M)

    matches = list(header.finditer(text))
    for n, m in enumerate(matches):
        end = matches[n + 1].start() if n + 1 < len(matches) else len(text)
        body = text[m.end():end]
        seq = int(m.group(3)) if m.group(3) else n + 1   # synthetic: doc order
        occ = None
        om = _re.search(r"occurred_at=([\d:T-]+)", body)
        if om:
            occ = om.group(1)
        out.append({"seq": seq, "time": m.group(1), "role": m.group(2),
                    "occurred_at": occ, "body": body})
    return out

def read_evidence(pointer_key, max_chars=400):
    """One short evidence line for a retrieved decision, not the transcript."""
    ensure()
    if not os.path.isdir(EVENTS_DIR):
        return ""
    files = sorted(os.listdir(EVENTS_DIR), reverse=True)[:2]
    for fn in files:
        if not fn.endswith(".md"):
            continue
        p = os.path.join(EVENTS_DIR, fn)
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
        except Exception:
            continue
        idx = txt.find(pointer_key)
        if idx >= 0:
            seg = txt[max(0, idx - 60): idx + max_chars]
            return seg.replace("\n", " ").strip()
    return ""


# ============================================================== L3  index
def _tags(text, limit=4):
    """Tokenize for indexing and querying.

    The previous version used `[\u4e00-\u9fff]{2,4}`, which greedily ate runs of
    Chinese as single tokens: "订单服务" became one tag and could never match an
    indexed "订单退款流程", because neither contains the other. Chinese has no
    spaces, so whole-phrase tokens only match identical phrases.

    Now a CJK run is expanded into its 2-character n-grams alongside the whole
    run. "订单服务" yields 订单, 单服, 服务 -- and 订单 hits 订单退款. Bigrams are
    the standard cheap answer for CJK without a dictionary: no dependency, no
    memory cost, and obviously inspectable.

    ASCII and numbers still come through as whole words.
    """
    out = []
    seen = set()

    def push(w):
        lw = w.lower()
        if lw and lw not in seen:
            seen.add(lw)
            out.append(w)

    # CJK runs: whole run plus every bigram
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        push(run)
        if len(run) >= 3:
            for i in range(len(run) - 1):
                push(run[i:i + 2])
        if len(out) >= limit * 3:
            break

    # ASCII / digits as whole words
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_\-]{1,}|\d+", text):
        push(w)

    return out[:limit]


def rebuild_index(decisions=None, facts=None):
    """Rebuild index.md from active decisions and facts.

    Accepting pre-loaded data avoids a redundant read: write_decision has just
    loaded and modified `data`, and the previous version made rebuild_index read
    the same file back from disk. Profiled at 100 rows: rebuild_index was 67% of
    a write, and roughly half of that was this second read.
    """
    ensure()
    dec = decisions if decisions is not None else load_decisions()
    fac = facts if facts is not None else load_facts()

    lines = ["# index", ""]
    for did in sorted(dec.keys()):
        d = dec[did]
        if d.get("status") != "active":
            continue
        head = "[%s] %s: %s" % (did, d.get("topic", ""),
                                str(d.get("value", ""))[:60])
        head = head.replace("\n", " ")
        tkey = d.get("topic_key", "") or "-"
        ev = d.get("event", "") or "-"
        tags = ",".join(_tags(d.get("topic", "") + " " + str(d.get("value", ""))
                              + " " + str(d.get("event", ""))))
        lines.append("%s | key:%s | ev:%s | tags:%s" % (head, tkey, ev, tags))

    for k, v in sorted(fac.items()):
        head = "[F:%s] %s" % (k, str(v.get("value", ""))[:60])
        head = head.replace("\n", " ")
        tags = ",".join(_tags(k + " " + str(v.get("value", ""))))
        lines.append("%s | key:- | tags:%s" % (head, tags))

    # Retrieval hints join the index as their own lines, shaped
    # [H-0001->D-0007]. A hit resolves to the source decision, and only the
    # decision's text is ever injected -- the hint is a door, not a fact.
    try:
        import hints as _hints
        _hints.set_session(_ACTIVE_SESSION)
        for hl in _hints.hint_index_lines():
            lines.append(hl)
    except Exception:
        pass

    with open(INDEX_MD, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return INDEX_MD


# ------------------------------------------------------------------ synonyms
#
# Pure substring matching cannot connect "这个项目要花多少钱" with "项目A预算".
# The benchmark measured it: paraphrase cases scored 0.33 recall while exact
# matches scored 1.00.
#
# A hand-maintained table fixes the common cases at almost zero cost -- no
# tokenizer, no model, no extra memory. The reviewer's judgement was that BM25
# should wait until this is measured insufficient, and that is right: a synonym
# map is inspectable and has no ambiguity about why a match happened.
#
# Format: canonical term -> aliases. Either side can appear in the query.
SYNONYM_PATH = None       # resolved against MEM at call time


_DEFAULT_SYNONYMS = {
    "预算": ["花多少钱", "成本", "费用", "开销", "多少钱"],
    "负责人": ["谁负责", "由谁", "主管", "归谁"],
    "交付": ["什么时候上线", "交付日", "截止", "deadline", "上线时间"],
    "技术栈": ["框架", "用什么写", "用的什么库", "用什么框架", "tech stack"],
    "估值": ["值多少钱", "估价", "valuation"],
    "流程": ["怎么走", "怎么办", "手续", "要走什么", "走什么流程", "审批流程"],
    "时限": ["多久", "多长时间", "期限"],
    "语言": ["说什么话", "用中文还是英文"],
    "详细度": ["多详细", "说多细", "长度"],
    "编辑器": ["IDE", "开发工具"],
    "注释": ["comment", "code comment"],
}


def _load_synonyms():
    """Merge the built-in table with an optional user file (data/memory/synonyms.json)."""
    table = {k: list(v) for k, v in _DEFAULT_SYNONYMS.items()}
    path = os.path.join(MEM, "synonyms.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                extra = json.load(f)
            for k, v in (extra or {}).items():
                if isinstance(v, list):
                    table.setdefault(k, [])
                    table[k].extend(v)
        except Exception:
            pass
    return table


def expand_query(query, max_extra=4):
    """Return the query plus a few canonical terms it implies.

    Expansion is deliberately additive: the original query is always kept, so a
    synonym can only add candidates, never replace a literal match. That keeps
    exact matches ranked first and makes a bad synonym entry harmless rather than
    destructive.
    """
    q = (query or "").strip()
    if not q:
        return q
    table = _load_synonyms()
    extra = []
    for canonical, aliases in table.items():
        if canonical in q:
            continue
        for a in aliases:
            if a and a in q:
                extra.append(canonical)
                break
        if len(extra) >= max_extra:
            break
    if not extra:
        return q
    return q + " " + " ".join(extra[:max_extra])


def search(query, top_k=TOP_K):
    ensure()
    if not os.path.exists(INDEX_MD):
        rebuild_index()
    with open(INDEX_MD, "r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]

    q = set(w.lower() for w in _tags(query, limit=8))
    if not q:
        q = set(w.lower() for w in re.findall(r"\w+", query))

    scored = []
    for i, ln in enumerate(lines):
        low = ln.lower()
        if not any(w and w in low for w in q):
            continue

        # event anchor counts double: it is the primary index humans use, while
        # time is only a derived attribute (and a weak cue on its own)
        ev = ""
        mev = re.search(r"\|\s*ev:([^|]*)\|", ln)
        if mev:
            ev = mev.group(1).lower()
        ev_hits = sum(1 for w in q if w and w in ev) if ev and ev != "-" else 0

        score = sum(1 for w in q if w and w in low) + 2 * ev_hits

        # L1: retrieval-path strength. Weight, not truth -- a repeatedly
        # recalled wrong entry scores just as high (illusory truth effect).
        # Correctness is underwritten by the event log, never by this weight.
        did_w = 1.0
        mdid = re.match(r"^\[(D-\d+)\]", ln)
        if mdid and _strength is not None:
            did_w = _strength.score(mdid.group(1))

        scored.append((score * did_w, ev_hits, i, ln))

    # score first, then event relevance, then recency as the final tiebreak
    scored.sort(key=lambda t: (-t[0], -t[1], -t[2]))
    return [{"line": ln, "score": s, "ev": e}
            for s, e, i, ln in scored[:top_k]]


def evidence_count(did):
    """How many raw event entries mention this decision.

    Surfaced next to a decision so a high retrieval weight never reads as high
    trustworthiness on its own. Weight says "recalled often"; this says "checked
    against the log".
    """
    ensure()
    if not os.path.isdir(EVENTS_DIR):
        return 0
    n = 0
    for fn in os.listdir(EVENTS_DIR):
        if not fn.endswith(".md"):
            continue
        try:
            with open(os.path.join(EVENTS_DIR, fn), "r", encoding="utf-8",
                      errors="replace") as f:
                if did in f.read():
                    n += 1
        except Exception:
            pass
    return n


def resolve(line, with_evidence=True):
    m = re.match(r"^\[(D-\d+)\]\s*(.*?)\s*\|\s*(?:key:[^|]*\|\s*)?(?:ev:[^|]*\|\s*)?tags:", line)
    if m:
        did = m.group(1)
        out = "%s: %s" % (did, m.group(2))
        if with_evidence:
            # a count, not the transcript: the article's point is that the brain
            # stores a gist, not the raw text. The evidence stays on disk.
            n = evidence_count(did)
            if n:
                out += "  (证据 %d 处)" % n
        return out[:SNIPPET_CHAR_CAP]

    m = re.match(r"^\[F:([^\]]+)\]\s*(.*?)\s*\|\s*(?:key:[^|]*\|\s*)?(?:ev:[^|]*\|\s*)?tags:", line)
    if m:
        return ("%s: %s" % (m.group(1), m.group(2)))[:SNIPPET_CHAR_CAP]

    return line[:SNIPPET_CHAR_CAP]


# ---------------------------------------------------------------- chunked recall
#
# Rationale (from the "human context" article):
#   the brain holds 3-5 CHUNKS, not 3-5 facts, and it does not retain raw text --
#   it fuses input into an abstract summary. Two consequences for this store:
#
#   1. Retrieval must return a small number of *grouped* units. Two unrelated
#      single lines are worse than one chunk that consolidates a whole topic.
#   2. Raw evidence should not be pasted into the window. The old resolve()
#      appended `(证据: ...120 chars)` of transcript, which is exactly the
#      "store the novel verbatim" failure the article describes.
#
# CHUNK_ROOT_MAX caps how many distinct roots reach the model, mirroring the
# 3-5 chunk limit.

# Sized for a 6K working budget inside an 8K window (design at 6K, allow up to
# 8K, degrade on paging). The human 3-5 chunk limit is the ceiling; 3 is the
# default so there is headroom to grow before the window is at risk.
CHUNK_ROOT_MAX = 5          # absolute ceiling for retrieval
CHUNK_ROOT_DEFAULT = 3      # what a normal turn uses
# A hint match is weaker evidence than a literal match: the hint is a guess at
# how someone might phrase the question, so it scores below the real text.
HINT_DISCOUNT = 0.6

CHUNK_VALUE_CAP = 80        # per-dimension text (raised from 60 at 6K)
CHUNK_TOTAL_CAP = 480       # one chunk never exceeds this

# Degrade order is fixed: retrieval first, then Recent turns, never the output
# reserve and never the system/state card. Cutting output produces silence,
# which is worse than knowing less.
RETRIEVAL_TOKENS_DESIGN = 1800
RETRIEVAL_TOKENS_SAFE = 900


def _root_of(topic_key, topic):
    """The entity a decision belongs to: `projecta` from `projecta.budget`."""
    key = normalize_topic_key(topic_key or "")
    if key and "." in key:
        return key.split(".", 1)[0]
    # no key: fall back to the topic text up to the first separator
    t = (topic or "").strip()
    for sep in ("的", "：", ":", " "):
        if sep in t:
            t = t.split(sep, 1)[0]
            break
    return t[:20] or "misc"


def _dimension_of(topic_key, topic):
    """The dimension inside a root: `budget` from `projecta.budget`."""
    key = normalize_topic_key(topic_key or "")
    if key and "." in key:
        return key.split(".", 1)[1]
    return (topic or "").strip()[:16] or "value"


def build_chunks(query, max_roots=CHUNK_ROOT_MAX, extra_lines=None):
    """Group matched decisions by entity and return a few consolidated chunks.

    Returns a list of dicts:
        {"root": str, "text": str, "dims": int, "ids": [str]}

    `text` is one line per dimension, joined by "; " -- a chunk the model can
    scan in a single glance instead of several disconnected fragments.
    """
    ensure()
    rows = _matched_rows(query, extra_lines=extra_lines)

    groups = {}
    for r in rows:
        root = _root_of(r.get("topic_key"), r.get("topic"))
        groups.setdefault(root, []).append(r)

    # rank roots by total match score, then by recency of their newest member
    def rank(item):
        root, items = item
        score = sum(i["score"] for i in items)
        newest = max(i.get("order", 0) for i in items)
        return (-score, -newest)

    chunks = []
    for root, items in sorted(groups.items(), key=rank)[:max_roots]:
        items.sort(key=lambda i: -(i.get("order") or 0))
        parts = []
        ids = []
        for it in items:
            dim = _dimension_of(it.get("topic_key"), it.get("topic"))
            val = str(it.get("value", "")).strip()[:CHUNK_VALUE_CAP]

            # Include the human topic, not just the dimension token.
            #
            # `budget=60万` is nearly useless to read: it says nothing about
            # WHICH budget. The full topic ("项目A预算") costs a few tokens and
            # makes the chunk self-explanatory. Measured before this change: an
            # entire 6-decision fixture produced 30 tokens against a 1800 budget
            # (1.7% utilisation) -- the chunks were so terse they carried almost
            # no information.
            topic = str(it.get("topic") or "").strip()
            if topic and topic != dim and not topic.startswith(root):
                # keep both: the readable name and the precise dimension
                parts.append("%s(%s)=%s" % (topic, dim, val))
            else:
                parts.append("%s=%s" % (dim, val))
            ids.append(it.get("id"))
        text = "[%s] %s" % (root, "; ".join(parts))
        if len(text) > CHUNK_TOTAL_CAP:
            text = text[: CHUNK_TOTAL_CAP - 1] + "…"
        # carry the summed relevance out so a cross-scope merge can rank by
        # actual match quality instead of by scope alone
        agg = {"keyword": 0.0, "event_anchor": 0.0}
        via = []
        for it in items:
            for k, v in (it.get("parts") or {}).items():
                # parts must stay numeric; anything non-numeric is metadata and
                # would break the sum (a via_hint string did exactly that)
                if isinstance(v, (int, float)):
                    agg[k] = agg.get(k, 0.0) + float(v)
            if it.get("via_hint"):
                via.append(it["via_hint"])
        chunks.append({"root": root, "text": text,
                       "dims": len(parts), "ids": ids,
                       "score": sum(i["score"] for i in items),
                       "parts": agg,
                       "via_hints": via})
    return chunks


def _matched_rows(query, extra_lines=None):
    """Join index matches back to their decision records.

    Matching happens on index lines (keyword), but the chunk needs structured
    fields, so each hit is resolved to its decision entry here. Facts are folded
    in as single-dimension pseudo-decisions.
    """
    dec = load_decisions()
    fac = load_facts()
    rows = []
    order = 0

    # expansion happens here, once, so every caller benefits without having to
    # remember to expand first
    hits = search(expand_query(query), top_k=max(6, TOP_K * 4))
    for h in hits:
        line = h["line"]
        order += 1
        # any scope prefix: D- session, G- global, P- project. Hardcoding D- made
        # every Global row invisible to retrieval (verified: [G-0001] matched
        # nothing, so a query for its own topic returned zero chunks).
        # hint line: [H-0001->D-0007] ... -- follow the arrow to the decision.
        # The hint's own text is never returned; scoring is discounted because a
        # hint is a guess about how someone might ask, not the fact itself.
        mh = re.match(r"^\[(H-\d+)->([DGP]-\d+)\]", line)
        if mh:
            hid, src_id = mh.group(1), mh.group(2)
            d = dec.get(src_id)
            if not d or d.get("status") != "active":
                continue
            kw = float(h["score"]) * HINT_DISCOUNT
            ev_bonus = 2.0 * float(h.get("ev", 0))
            rows.append({
                "id": src_id,
                "topic": d.get("topic", ""),
                "topic_key": d.get("topic_key", ""),
                "value": d.get("value", ""),
                "event": d.get("event", ""),
                "score": kw + ev_bonus,
                "parts": {"keyword": kw, "event_anchor": ev_bonus},
                "via_hint": hid,
                "order": order,
            })
            continue

        m = re.match(r"^\[([DGP]-\d+)\]", line)
        if m:
            d = dec.get(m.group(1))
            if not d or d.get("status") != "active":
                continue
            kw = float(h["score"])
            ev_bonus = 2.0 * float(h.get("ev", 0))
            rows.append({
                "id": m.group(1),
                "topic": d.get("topic", ""),
                "topic_key": d.get("topic_key", ""),
                "value": d.get("value", ""),
                "event": d.get("event", ""),
                "score": kw + ev_bonus,
                # kept so a surprising ranking can be explained instead of
                # guessed at. Without this the only way to understand a bad
                # order was to re-derive it by hand.
                "parts": {"keyword": kw, "event_anchor": ev_bonus},
                "order": order,
            })
            continue
        mf = re.match(r"^\[F:([^\]]+)\]\s*(.*?)\s*\|", line)
        if mf:
            k = mf.group(1)
            v = fac.get(k, {}).get("value", "")
            rows.append({
                "id": "F:" + k,
                "topic": k,
                "topic_key": "",
                "value": v,
                "score": h["score"],
                "order": order,
            })
    return rows


def recall(query, max_roots=CHUNK_ROOT_MAX):
    """Public entry point: 3-5 consolidated chunks for this query.

    Falls back to an empty list rather than injecting weak matches; a miss costs
    nothing, which is the only sustainable "unlimited memory" illusion.
    """
    return [c["text"] for c in build_chunks(query, max_roots=max_roots)]


# Runtime budget guard. Character caps only approximate tokens (CJK ~1.5-2
# chars/token, ASCII ~4), so an over-budget block would otherwise be truncated by
# the server from the TAIL -- eating the output reserve instead of dropping a
# low-priority memory. Dropping whole chunks is the controlled equivalent.
# Legacy fallback only. profiles.py decides the real budget per (profile, tier);
# this constant is used solely when profiles cannot be imported.
MEM_TOKEN_BUDGET = int(os.environ.get("BONSAI_MEM_TOKEN_BUDGET",
                                      str(RETRIEVAL_TOKENS_DESIGN)))

# Pressure tracking: when the assembled context keeps landing close to the
# window, retrieval drops to the safe tier on the next turn. Paging is sticky,
# not per-request, because whatever else holds memory rarely leaves between
# turns.
_CONTEXT = int(os.environ.get("BONSAI_CONTEXT", "8192"))
_PRESSURE_LOG = os.path.join(MEM, "pressure.json")


def _load_pressure():
    if not os.path.exists(_PRESSURE_LOG):
        return {"safe": False, "events": 0}
    try:
        with open(_PRESSURE_LOG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"safe": False, "events": 0}


def _save_pressure(d):
    ensure()
    try:
        _atomic_write_json(_PRESSURE_LOG, d)
    except Exception:
        pass


def current_tier():
    """'design' or 'safe' -- what retrieval gets this turn."""
    return "safe" if _load_pressure().get("safe") else "design"


def note_context_usage(prompt_tokens):
    """Feed back how large the last prompt was.

    Crossing 85% of the window switches to the safe tier and records the event,
    so a later drop in answer quality can be traced to paging rather than
    guessed at.
    """
    budget = int(_CONTEXT * 0.85)
    d = _load_pressure()
    was_safe = bool(d.get("safe"))
    now_safe = prompt_tokens >= budget

    if now_safe and not was_safe:
        d["events"] = d.get("events", 0) + 1
        d["last_tokens"] = prompt_tokens
        append_event("**上下文压力**：prompt %d tokens ≥ %d（窗口 %d），"
                     "检索降到安全档" % (prompt_tokens, budget, _CONTEXT),
                     role="pressure")
    elif not now_safe and was_safe and prompt_tokens < budget * 0.7:
        # only leave the safe tier after a clear margin, not on a single good turn
        append_event("**上下文压力解除**：prompt %d tokens 回落到 %d 以下"
                     % (prompt_tokens, int(budget * 0.7)), role="pressure")

    d["safe"] = now_safe
    _save_pressure(d)
    return current_tier()


def tier_budget(profile="general"):
    """Retrieval token allowance for the current tier and profile.

    Delegates to profiles.py, which is the SINGLE source of truth for the budget
    table. This function used to read a module-level MEM_TOKEN_BUDGET while the
    worker separately called profiles.resolve() -- two independent numbers that
    happened to agree at 1800. Changing one would have silently disagreed with
    the other.
    """
    try:
        import profiles as _p
        return _p.resolve(profile, current_tier())["retrieval"]
    except Exception:
        return RETRIEVAL_TOKENS_SAFE if current_tier() == "safe" else MEM_TOKEN_BUDGET


def tier_roots(profile="general"):
    """Chunk count for the current tier and profile (profiles.py is authoritative)."""
    try:
        import profiles as _p
        return _p.resolve(profile, current_tier())["chunk_roots"]
    except Exception:
        return 2 if current_tier() == "safe" else CHUNK_ROOT_DEFAULT


# Recent turns move only AFTER retrieval is exhausted. A lost turn is annoying
# but still answerable; a lost output reserve produces silence.
RECENT_TURNS_DESIGN = 4
RECENT_TURNS_SAFE = 2


def tier_recent_turns():
    return RECENT_TURNS_SAFE if current_tier() == "safe" else RECENT_TURNS_DESIGN


def estimate_tokens(text):
    """Cheap token estimate without a tokenizer round-trip.

    CJK characters cost about 1 token each, ASCII about 1/4. Mixing the two
    rates is accurate enough for a budget guard whose alternative is no guard.
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    rest = len(text) - cjk
    return cjk + rest // 4


# --------------------------------------------------------------- memory types
#
# Until now "is this a standing instruction?" was answered by inspecting the key
# string: keys starting with `user.` or `user.pref.` were treated as preferences.
# That is a naming convention standing in for a data model, and it breaks the
# moment a third kind appears:
#
#   user.timezone          a fact, but matches the prefix -> injected always
#   policy.retention       a standing rule, but matches nothing -> never injected
#
# The reviewer's point: promote the convention to an explicit field so the answer
# lives in the record, not in a regex.
#
#   preference  standing instruction, always injected (language, verbosity)
#   constraint  a rule about what is allowed; retrieved by relevance, and the
#               main consumer of retrieval hints
#   fact        a value you look up (budget, path, version)
#   note        free-form, low priority
#
# Type is assigned at write time and stored. Reading never guesses.
TYPE_PREFERENCE = "preference"
TYPE_CONSTRAINT = "constraint"
TYPE_FACT = "fact"
TYPE_NOTE = "note"

MEMORY_TYPES = (TYPE_PREFERENCE, TYPE_CONSTRAINT, TYPE_FACT, TYPE_NOTE)

# Types that must be present regardless of query relevance. A preference is not
# an answer to anything -- "answer in Chinese" shares no characters with any
# question, so relevance retrieval scores it zero.
ALWAYS_ON_TYPES = (TYPE_PREFERENCE,)


def infer_type(topic_key, topic, value):
    """Best-effort type for callers that do not pass one.

    Kept deliberately narrow: it only handles the two shapes that are obvious
    from the data, and defaults to `fact`. Guessing wrong about a preference
    means injecting something irrelevant every turn, so the fallback is the
    quiet option.
    """
    key = (topic_key or "").lower()
    val = str(value or "")

    if key.startswith("user.pref.") or key.startswith("pref."):
        return TYPE_PREFERENCE

    # rule-shaped wording, same heuristic the hints layer uses
    RULE_WORDS = ("只", "不", "必须", "禁止", "仅", "需", "应", "允许",
                  "要求", "限制", "always", "never", "must", "only")
    if len(val) >= 6 and any(w in val for w in RULE_WORDS):
        return TYPE_CONSTRAINT

    return TYPE_FACT


# ------------------------------------------------------------ always-on prefs
#
# Global preferences are not answers to a question -- they are standing
# instructions that shape HOW every answer is produced. Retrieving them by
# keyword relevance is a category error: "回答语言=默认中文" shares no characters
# with "介绍一下部署方式", so it scores zero and is never injected.
#
# The end-to-end test made this visible. Six cases passed while the language
# preference was never retrieved once: the model answered in Chinese because the
# prompt was Chinese, not because it read the preference. A pass that does not
# come from the mechanism under test is worse than a failure -- it advertises
# coverage that does not exist.
#
# So: preferences with the `user.pref.` or `user.` key prefix are always
# included, subject to their own small token allowance, never dropped for
# irrelevance.
PREF_KEY_PREFIXES = ("user.pref.", "user.")   # legacy fallback only


def _row_type(row):
    """Type of a stored row, with a fallback for records written before the field.

    Old rows have no memory_type. Rather than migrate files, derive it once at
    read time from the same rule the writer uses -- the value is stable, so this
    is deterministic, and new writes carry the field so the fallback shrinks on
    its own.
    """
    t = (row.get("memory_type") or "").strip()
    if t in MEMORY_TYPES:
        return t
    return infer_type(row.get("topic_key", ""), row.get("topic", ""),
                      row.get("value", ""))
PREF_TOKEN_BUDGET = 240


def always_on_preferences(session_id=None, token_budget=None):
    """Standing instructions that must be present regardless of the query."""
    token_budget = token_budget or PREF_TOKEN_BUDGET
    collected = []

    for scope, sid in (("global", "global"), ("session", session_id)):
        if not sid:
            continue
        store = get_store(scope, sid)
        if not store.exists():
            continue
        try:
            with store.activate():
                rows = active_decisions()
                for did, row in rows:
                    if _row_type(row) not in ALWAYS_ON_TYPES:
                        continue
                    collected.append({
                        "id": did,
                        "scope": scope,
                        "topic": row.get("topic", ""),
                        "value": row.get("value", ""),
                    })
        except Exception:
            continue

    if not collected:
        return [], 0

    lines = []
    used = 0
    for p in collected:
        text = "%s: %s" % (p["topic"], p["value"])
        cost = estimate_tokens(text)
        if used + cost > token_budget:
            break
        lines.append(text)
        used += cost
    return lines, used


def build_scoped_chunks(query, session_id=None, include_global=True,
                        include_project=None, max_roots=None):
    """Retrieve from several scopes and merge into one ranked chunk list.

    Read order is Session -> Project -> Global, but that is NOT the final ranking.
    The reviewer's warning matters here: a Global preference ("answer briefly")
    must not outrank a concrete current-task instruction ("write a 5000-word
    design doc"). Scope order decides what gets picked up first; the score
    decides what survives the budget.

    Only scopes that actually exist are read, so this is a no-op until Global or
    Project data is created (milestone 2.1.2 stays backwards compatible).
    """
    max_roots = max_roots or CHUNK_ROOT_DEFAULT
    collected = []

    order = []
    if session_id:
        order.append(("session", session_id))
    if include_project:
        order.append(("project", include_project))
    if include_global:
        order.append(("global", "global"))

    for scope, sid in order:
        store = get_store(scope, sid)
        if not store.exists():
            continue
        try:
            with store.activate():
                # hints live in the same scope; bind them before building the
                # index view, otherwise a query in session B would consult the
                # hint file of whichever session happened to be bound last
                try:
                    import hints as _h
                    _h.set_session(store.scope_id)
                except Exception:
                    pass
                for ch in build_chunks(query, max_roots=max_roots):
                    ch = dict(ch)
                    ch["scope"] = scope
                    ch["scope_id"] = sid
                    # Session rows win ties: they are the most specific context.
                    # Small additive nudge rather than a multiplier, so a much
                    # better Global match can still float above a weak Session one.
                    ch["scope_bonus"] = {"session": 2.0,
                                         "project": 1.0,
                                         "global": 0.5}.get(scope, 0.0)
                    collected.append(ch)
        except Exception:
            continue

    # Rank by relevance, with the scope bonus as a tie-breaker only.
    #
    # Two bugs were here. First, chunks carried no score, so the sort key was the
    # constant scope bonus -- which meant the result was ordered purely by scope
    # (Session, Project, Global) and never by how well anything matched. Second,
    # merging used `root` alone, so a Session chunk with root "user" replaced the
    # Global chunk with root "user" wholesale: Global dimensions the Session did
    # not happen to have (timezone, response style) vanished, making a populated
    # Global look empty.
    #
    # Now keyed by (scope, root) so each scope keeps its own chunk, and sorted by
    # score with a small nudge for scope specificity.
    dedup = {}
    for ch in collected:
        k = (ch.get("scope"), ch.get("root"))
        prev = dedup.get(k)
        if prev is None or ch.get("score", 0) > prev.get("score", 0):
            dedup[k] = ch

    def rank_key(c):
        bonus = c.get("scope_bonus", 0.0)
        score = c.get("score", 0.0)
        # relevance dominates; the bonus only separates near-equal matches
        return -(score + bonus)

    merged = sorted(dedup.values(), key=rank_key)[:max_roots]

    # trim to the token budget, dropping whole chunks from the tail
    budget = tier_budget()
    out, used = [], 0
    for ch in merged:
        cost = estimate_tokens(ch.get("text", ""))
        if out and used + cost > budget:
            break
        out.append(ch)
        used += cost
    return out


def recall_block(query, max_roots=None, token_budget=None):
    """Ready-to-inject [MEM] block, or empty string when nothing is relevant.

    Both the chunk count and the token allowance follow the current budget tier
    unless overridden. Chunks are dropped from the tail of the priority list, so
    the highest-ranked memory always survives -- retrieval is the first thing to
    give way under pressure, never the output reserve.
    """
    if max_roots is None:
        max_roots = tier_roots()
    if token_budget is None:
        token_budget = tier_budget()

    prefs, pref_tokens = always_on_preferences(session_id=_ACTIVE_SESSION)
    chunks = recall(query, max_roots=max_roots)

    parts = []
    if prefs:
        parts.append("[PREFS]\n" + "\n".join("· " + p for p in prefs))
    if chunks:
        parts.append("[MEM]\n" + "\n".join("· " + c for c in chunks))
    if not parts:
        return ""

    kept = list(chunks)
    while True:
        block_parts = []
        if prefs:
            block_parts.append("[PREFS]\n" + "\n".join("· " + p for p in prefs))
        if kept:
            block_parts.append("[MEM]\n" + "\n".join("· " + c for c in kept))
        block = "\n\n".join(block_parts)
        if estimate_tokens(block) <= token_budget or not kept:
            return block
        kept.pop()

    kept = list(chunks)
    while kept:
        block = "[MEM]\n" + "\n".join("· " + c for c in kept)
        if estimate_tokens(block) <= token_budget:
            return block
        kept.pop()          # drop the weakest chunk, keep the rest

    return ""


# ---------------------------------------------------------------- reinforcement
#
# The source material is explicit: strengthening requires a SUCCESSFUL RETRIEVAL,
# not mere exposure. Lying in the index and matching a keyword is exposure; only
# an entry that actually informed the answer should gain weight. The harness has
# no reliable way to tell those apart automatically, so reinforcement is an
# explicit call made after a turn that used the memory -- never from search().

def reinforce(ids, cues=None):
    """Record a successful recall for the given decision ids.

    Call this after a turn where the injected [MEM] actually mattered, passing
    the ids that were injected. Do not call it from search().
    """
    if _strength is None:
        return []
    out = []
    for did in ids or []:
        if not did:
            continue
        try:
            out.append(_strength.record_recall(did, cues=cues))
        except Exception:
            pass
    return out


def verification_bonus(did):
    """L2: the conclusion was re-confirmed by fresh evidence."""
    if _strength is None:
        return None
    try:
        return _strength.record_verification(did)
    except Exception:
        return None


def strength_cues(did):
    """Extra surface forms learned from repeated use (multi-cue redundancy)."""
    if _strength is None:
        return []
    try:
        return _strength.cues_for(did)
    except Exception:
        return []


def promotion_candidates(min_hit=3, min_verified=2):
    """L3 hand-off used by dreaming: entries strong enough to be folded."""
    if _strength is None:
        return []
    try:
        return _strength.promote_candidates(min_hit=min_hit,
                                            min_verified=min_verified)
    except Exception:
        return []


def active_decisions():
    d = load_decisions()
    return [(k, v) for k, v in sorted(d.items()) if v.get("status") == "active"]


if __name__ == "__main__":
    import sys
    ensure()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "init":
        rebuild_index()
        print("ok:", MEM)
    elif cmd == "state":
        print(read_state())
    elif cmd == "index":
        print(open(INDEX_MD, encoding="utf-8").read()
              if os.path.exists(INDEX_MD) else "(empty)")
    elif cmd == "decisions":
        for k, v in active_decisions():
            print("  %s | %-22s | %s = %s"
                  % (k, v.get("topic_key", "-"), v["topic"], v["value"]))
    elif cmd == "search":
        q = " ".join(sys.argv[2:])
        for h in search(q):
            print("score=%d  %s" % (h["score"], resolve(h["line"])))
    else:
        print(read_state())
        print(open(INDEX_MD, encoding="utf-8").read()
              if os.path.exists(INDEX_MD) else "(empty)")
