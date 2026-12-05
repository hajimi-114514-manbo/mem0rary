# strength.py - memory strength, modelled on the three layers of repetition
#
# The source material distinguishes three layers, and only the first one is the
# naive "add a counter" version:
#
#   L1 retrieval path  the cue->target link gets stronger, so the entry wins
#                      more competitive recalls. This is a WEIGHT.
#   L2 representation  the trace itself gets richer: more cues, finer detail,
#                      redundancy. This is CONTENT QUALITY, not a counter.
#   L3 consolidation   offline reorganisation moves episodic traces into semantic
#                      conclusions; the index structure itself changes.
#
# Two consequences drive this module:
#
#   a) A counter alone only models L1. Making it the whole system would be the
#      classic mistake of "priority equals importance".
#   b) Strength is morally neutral. Repeatedly recalled wrong content gains the
#      same weight as right content (illusory truth effect). Correctness must be
#      underwritten separately by the evidence log and by dream-time supersede,
#      never by this file.
#
# So strength here is deliberately split:
#   hit_count   counts SUCCESSFUL recalls only. Merely being present in the index
#               is exposure, not recall, and must not raise strength -- the
#               fluency-vs-retrievability distinction in the source.
#   cues        L2: extra surface forms contributed when the entry is reinforced.
#   verified    L2: how many times the conclusion was re-confirmed.
import json
import os
import time
from datetime import datetime

BASE = r"D:\Tools\bonsai-agent"
MEM = os.path.join(BASE, "data", "memory")
STRENGTH = os.path.join(MEM, "strength.json")

# Recency half-life. Retrieval strength decays so that a stale winner does not
# permanently outrank a fresh, better match.
HALF_LIFE_DAYS = 14.0

# Spacing effect: reinforcing twice within this window counts once. Distributed
# repetition beats massed repetition, and the counter should reflect that rather
# than rewarding hammering the same entry in one session.
SPACING_MIN_HOURS = 6.0


def ensure():
    os.makedirs(MEM, exist_ok=True)


# Reading the strength file on every score() call was the single largest cost in
# retrieval. Profiled: search() over 201 index rows called score() 4000 times,
# and each call ran ensure() -> two os.makedirs, then opened and parsed the file.
# 8060 path_exists + 4040 mkdir calls for one query.
#
# The cache is derived data only. It is dropped whenever anything writes, so it
# can never become the source of truth.
_CACHE = None
_CACHE_MTIME = None


def invalidate():
    """Forget the cached strength table."""
    global _CACHE, _CACHE_MTIME
    _CACHE = None
    _CACHE_MTIME = None


def _load():
    global _CACHE, _CACHE_MTIME
    try:
        mtime = os.path.getmtime(STRENGTH)
    except OSError:
        mtime = None

    if _CACHE is not None and _CACHE_MTIME == mtime:
        return _CACHE

    if mtime is None:
        _CACHE, _CACHE_MTIME = {}, None
        return _CACHE

    ensure()
    try:
        with open(STRENGTH, "r", encoding="utf-8") as f:
            _CACHE = json.load(f)
    except Exception:
        _CACHE = {}
    _CACHE_MTIME = mtime
    return _CACHE


def _save(d):
    global _CACHE, _CACHE_MTIME
    ensure()
    with open(STRENGTH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    _CACHE = None
    _CACHE_MTIME = None


def _blank():
    return {"hit": 0, "cues": [], "verified": 0, "last": 0.0, "created": 0.0}


def get(did):
    return _load().get(did) or _blank()


def decay_factor(last_ts, now=None):
    """Exponential decay by half-life. 1.0 right after use, 0.5 after one life."""
    if not last_ts:
        return 0.35          # never used: present but weak
    now = now or time.time()
    age_days = max(0.0, (now - last_ts) / 86400.0)
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def score(did, now=None):
    """Retrieval weight for ranking. Bounded, so no entry dominates forever."""
    s = get(did)
    now = now or time.time()

    # L1: saturating hit count. log keeps 100 recalls from burying everything.
    hit = s.get("hit", 0)
    import math
    hit_w = math.log1p(hit)                 # 0, .69, 1.10, 1.39, ...
    cue_w = 0.15 * min(len(s.get("cues") or []), 6)
    ver_w = 0.25 * min(s.get("verified", 0), 4)

    return (1.0 + hit_w + cue_w + ver_w) * decay_factor(s.get("last"), now)


def record_recall(did, cues=None):
    """Called ONLY when an entry actually contributed to an answer.

    Presence in the index is not recall; the caller must invoke this after the
    model used the entry, not when it merely matched the query.
    """
    d = _load()
    s = d.get(did) or _blank()
    now = time.time()

    last = s.get("last", 0.0)
    spaced = (now - last) >= SPACING_MIN_HOURS * 3600 or last == 0.0
    if spaced:
        s["hit"] = s.get("hit", 0) + 1
    else:
        # massed repetition: no strength gain, but do refresh recency
        pass
    s["last"] = now

    # L2: accumulate surface forms. Each distinct cue is extra redundancy.
    if cues:
        have = set(s.get("cues") or [])
        for c in cues:
            c = (c or "").strip()[:24]
            if c and c not in have and len(have) < 8:
                have.add(c)
        s["cues"] = sorted(have)

    if not s.get("created"):
        s["created"] = now
    d[did] = s
    _save(d)
    return s


def record_verification(did):
    """L2: the conclusion was re-confirmed by new evidence."""
    d = _load()
    s = d.get(did) or _blank()
    s["verified"] = s.get("verified", 0) + 1
    s["last"] = time.time()
    if not s.get("created"):
        s["created"] = time.time()
    d[did] = s
    _save(d)
    return s


def cues_for(did):
    return list(get(did).get("cues") or [])


def promote_candidates(min_hit=3, min_verified=2):
    """L3 hand-off: entries strong enough to be folded into a semantic summary.

    Dreaming consumes this list. Weighting is L1; knowing WHEN to rewrite the
    structure is L3, and that decision belongs to dream, not here.
    """
    d = _load()
    out = []
    for did, s in d.items():
        if s.get("hit", 0) >= min_hit or s.get("verified", 0) >= min_verified:
            out.append({"id": did, "hit": s.get("hit", 0),
                        "verified": s.get("verified", 0),
                        "cues": s.get("cues") or [],
                        "score": score(did)})
    out.sort(key=lambda r: -r["score"])
    return out


def stats():
    d = _load()
    if not d:
        return {"entries": 0, "total_hits": 0, "total_cues": 0}
    return {
        "entries": len(d),
        "total_hits": sum(v.get("hit", 0) for v in d.values()),
        "total_cues": sum(len(v.get("cues") or []) for v in d.values()),
        "top": sorted(
            ({"id": k, "hit": v.get("hit", 0), "score": round(score(k), 2)}
             for k, v in d.items()),
            key=lambda r: -r["score"])[:5],
    }


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        s = stats()
        print("记忆强度条目: %d" % s["entries"])
        print("累计命中: %d  累计线索: %d" % (s["total_hits"], s["total_cues"]))
        if s.get("top"):
            print("\n权重最高的:")
            for r in s["top"]:
                print("  %-8s hit=%d score=%.2f" % (r["id"], r["hit"], r["score"]))
        sys.exit(0)

    # self-test
    import shutil
    tmp = os.path.join(BASE, "data", "_strength_test.json")
    if os.path.exists(tmp):
        os.remove(tmp)
    STRENGTH = tmp

    print("decay: fresh=%.2f  14d=%.2f  28d=%.2f"
          % (decay_factor(time.time()),
             decay_factor(time.time() - 14 * 86400),
             decay_factor(time.time() - 28 * 86400)))

    # spacing: two recalls in the same minute must count once
    record_recall("D-0001", ["退款"])
    h1 = get("D-0001")["hit"]
    record_recall("D-0001", ["联调"])
    h2 = get("D-0001")["hit"]
    print("spacing: first=%d  immediate-second=%d (expect 1,1)" % (h1, h2))
    print("cues accumulated:", get("D-0001")["cues"])
    print("score:", round(score("D-0001"), 2))
