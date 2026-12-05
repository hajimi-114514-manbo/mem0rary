# profiles.py - scene profiles on top of the budget tiers
#
# Two dimensions, deliberately independent:
#
#   1. TIER  (design | safe)   -- how much pressure the machine is under.
#      Owned by memory_store.note_context_usage(); shrinks retrieval first when
#      the window gets crowded.
#
#   2. PROFILE (general | novel) -- what the task needs. The total plate and the
#      output floor stay fixed; only the internal allocation changes.
#
# The invariant both dimensions must respect:
#     total input + output reserve <= ~6K   (design at 6K, allow up to 8K)
#     output reserve >= 2000                (below this, a medium thinking trace
#                                            can eat the whole answer)
#
# Why a novel profile is worth its own shape: reading a long text is a stream,
# not a conversation. There is no useful "recent turns" history -- the current
# source block IS the context -- and retrieval only needs the entities that
# appear in this block. So the recent-turns allowance is handed to the block and
# the retrieval allowance is cut right down.
PROFILES = {
    "general": {
        "label": "通用任务",
        "system": 400,
        "state": 500,
        "recent_turns": 1200,
        "retrieval": 1800,
        "output_reserve": 2000,
        "chunk_roots": 5,
        # recent turns actually consulted; 0 means "do not replay history"
        "history_turns": 4,
    },
    "novel": {
        "label": "小说阅读",
        "system": 400,
        "state": 500,
        # no conversation history: the source block replaces it
        "recent_turns": 0,
        "retrieval": 500,
        "output_reserve": 2000,
        "chunk_roots": 2,
        "history_turns": 0,
        # the one thing that must not be cut: the text being read
        "source_block": 2500,
    },
}

# Degradation ladder, applied in this order when a tier steps down.
# Source block is absent from the ladder on purpose: cutting it means there is
# nothing left to read.
DEGRADE_ORDER = ("retrieval", "recent_turns", "foreshadows")

DEFAULT_PROFILE = "general"


def for_profile(name):
    return PROFILES.get(name) or PROFILES[DEFAULT_PROFILE]


def resolve(name=DEFAULT_PROFILE, tier="design"):
    """Concrete numbers for (profile, tier).

    On the safe tier retrieval halves and recent turns drop to 2, matching the
    existing degradation policy in memory_store. The output reserve is NOT
    reduced below its floor -- that is the rule the whole scheme exists to
    protect.
    """
    p = dict(for_profile(name))
    if tier == "safe":
        p["retrieval"] = max(300, p["retrieval"] // 2)
        if p["recent_turns"]:
            p["recent_turns"] = min(p["recent_turns"], 600)
            p["history_turns"] = min(p["history_turns"], 2)
        p["chunk_roots"] = max(1, p["chunk_roots"] // 2)
    p["tier"] = tier
    p["profile"] = name
    p["total"] = (p["system"] + p["state"] + p.get("source_block", 0)
                  + p["recent_turns"] + p["retrieval"] + p["output_reserve"])
    return p


def describe(name=DEFAULT_PROFILE, tier="design"):
    p = resolve(name, tier)
    bits = ["profile=%s tier=%s" % (p["profile"], p["tier"]),
            "sys=%d" % p["system"], "state=%d" % p["state"]]
    if p.get("source_block"):
        bits.append("block=%d" % p["source_block"])
    bits.append("turns=%d" % p["recent_turns"])
    bits.append("retr=%d" % p["retrieval"])
    bits.append("out=%d" % p["output_reserve"])
    bits.append("Σ=%d" % p["total"])
    return " | ".join(bits)


def validate():
    """Check every profile against the two hard invariants.

    Returns a list of violations; empty means the table is sane. Run this in a
    test rather than at import -- a bad number should fail loudly in CI, not
    silently reshape prompts at runtime.
    """
    problems = []
    for name, p in PROFILES.items():
        for tier in ("design", "safe"):
            r = resolve(name, tier)
            if r["output_reserve"] < 2000:
                problems.append("%s/%s: output reserve %d < 2000"
                                % (name, tier, r["output_reserve"]))
            if r["total"] > 6000:
                problems.append("%s/%s: total %d > 6000"
                                % (name, tier, r["total"]))
    return problems


if __name__ == "__main__":
    print("=== profiles ===")
    for name in PROFILES:
        for tier in ("design", "safe"):
            print(" ", describe(name, tier))
    print()
    bad = validate()
    if bad:
        print("VIOLATIONS:")
        for b in bad:
            print("  -", b)
    else:
        print("all profiles satisfy: output>=2000, total<=6000")
