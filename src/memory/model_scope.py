"""Make the session's model field actually partition memory.

Why this is needed, concretely:

  Bonsai and Qwen4 currently read and write the same data/memory store. A dream
  pass is model-driven -- it extracts decisions by reading events. A 4-bit Qwen4
  that misreads a table writes a decision a 27B model would never write, and the
  next Bonsai session inherits that mistake as established context. The memory
  layer would be silently contaminated by whichever model happened to run last.

  The two setups also have different budgets. Bonsai is planned for 6K with
  1800-token retrieval; Qwen4 has a 1M native context. The same chunk sizes and
  injection caps cannot serve both well, so tuning for one degrades the other.

`sessions/<id>.meta.json` already records `model`, but nothing reads it. Making it
authoritative reuses data that exists and keeps old sessions addressable.

Layout:

    data/memory/
      sessions/<id>/                       legacy, model recorded only in meta
      sessions/<model>/<id>/               new, one tree per model
      global/                              shared on purpose
      models/*.json                        machine state

Global stays shared: "answer in Chinese", "be concise" describe the user, not the
weights. Partitioning those would make the user re-teach preferences on every
switch.

This module only provides the path convention plus a resolver; it does not move
files. Migration is a separate, explicit step so a mistake here cannot orphan
data.
"""
import os

# memory_store owns MEM and the session binding; import it rather than
# duplicating the root path here.
import memory_store as m4


def model_key(model_id=None):
    """Normalise a model identifier to a directory name.

    model_manager reports keys like "bonsai" / "qwen4"; session meta may carry a
    full path or an alias. Keep only a safe token so a stray value cannot escape
    the sessions directory.
    """
    raw = (model_id or "").strip()
    if not raw:
        raw = "bonsai"                       # historical default
    base = os.path.basename(raw.replace("\\", "/"))
    base = base.replace(".gguf", "").lower()
    safe = "".join(ch for ch in base if ch.isalnum() or ch in "-_")
    return safe or "bonsai"


def is_partitioned():
    """True when the sessions directory already uses <model>/<id> layout."""
    root = os.path.join(m4.MEM, "sessions")
    if not os.path.isdir(root):
        return False
    for name in os.listdir(root):
        p = os.path.join(root, name)
        if os.path.isdir(p) and name in ("bonsai", "qwen4"):
            return True
    return False


def session_dir_for(model_id, session_id):
    """Directory for one session under one model."""
    return os.path.join(m4.MEM, "sessions", model_key(model_id), session_id)


def legacy_session_dir(session_id):
    """Where sessions lived before partitioning."""
    return os.path.join(m4.MEM, "sessions", session_id)


def resolve_session_dir(session_id, model_id=None, meta_model=None):
    """Find a session's directory, preferring the new layout.

    Order matters for existing installs: an old session sits directly under
    sessions/<id> with no model directory, so checking the partitioned path first
    would report "missing" for every pre-existing conversation. The legacy path is
    therefore checked second, and only for the model that wrote it.
    """
    mkey = model_key(model_id or meta_model)
    new = session_dir_for(mkey, session_id)
    if os.path.isdir(new):
        return new, "partitioned"

    old = legacy_session_dir(session_id)
    if os.path.isdir(old):
        # A legacy session belongs to whichever model recorded it. If the meta
        # says a different model, do not adopt it -- that is the exact cross-model
        # contamination this change exists to prevent.
        if meta_model is None or model_key(meta_model) == mkey:
            return old, "legacy"
        return None, "foreign-model"

    return None, "missing"


def ensure_session_dir(session_id, model_id):
    d = session_dir_for(model_id, session_id)
    os.makedirs(d, exist_ok=True)
    os.makedirs(os.path.join(d, "events"), exist_ok=True)
    return d


def describe():
    """Human-readable summary, used by the doctor panel."""
    root = os.path.join(m4.MEM, "sessions")
    lines = []
    if not os.path.isdir(root):
        return ["(no sessions directory)"]
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if not os.path.isdir(p):
            continue
        if name in ("bonsai", "qwen4"):
            n = len([x for x in os.listdir(p)
                     if os.path.isdir(os.path.join(p, x))])
            lines.append("%-10s %d 个会话" % (name, n))
        else:
            lines.append("(legacy)  %s" % name)
    return lines


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    print("partitioned:", is_partitioned())
    for line in describe():
        print(" ", line)
