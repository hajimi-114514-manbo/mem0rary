# pruner.py - head/marker/tail truncation for oversized tool output
#
# Design borrowed from @deepseek-ai/dsh-compaction-tool-result-pruner:
# replacing a long result with "first N + marker + last M" beats a plain
# prefix slice, because the useful part of a command's output is often at the
# END (errors, summaries, final status) while the beginning is boilerplate.
#
# Deterministic, single pass, no model call. The full original is written to a
# sidecar file so nothing is lost.
import hashlib
import json
import os
from datetime import datetime

BASE = r"D:\Tools\bonsai-agent"
RAW_DIR = os.path.join(BASE, "data", "raw_tool_output")

THRESHOLD = int(os.environ.get("BONSAI_PRUNE_THRESHOLD", "1600"))
HEAD = int(os.environ.get("BONSAI_PRUNE_HEAD", "900"))
TAIL = int(os.environ.get("BONSAI_PRUNE_TAIL", "400"))


def ensure():
    os.makedirs(RAW_DIR, exist_ok=True)


def store_raw(tool, args, text):
    """Keep the verbatim result so it can be re-read on demand."""
    ensure()
    h = hashlib.sha1(
        (tool + json.dumps(args, ensure_ascii=False, sort_keys=True) + (text or ""))
        .encode("utf-8")
    ).hexdigest()[:10]
    path = os.path.join(RAW_DIR, "R-%s.txt" % h)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text or "")
    return "R-%s" % h, path


def prune(text, threshold=None, head=None, tail=None):
    """Return (pruned_text, was_pruned). Pure function, no side effects."""
    threshold = THRESHOLD if threshold is None else threshold
    head = HEAD if head is None else head
    tail = TAIL if tail is None else tail

    if text is None:
        return "", False
    t = str(text)

    # head + marker + tail must fit inside the threshold, or we would grow
    marker_budget = 80
    if head + tail + marker_budget > threshold:
        # shrink proportionally rather than violate the bound
        scale = (threshold - marker_budget) / float(head + tail)
        head = max(50, int(head * scale))
        tail = max(30, int(tail * scale))

    if len(t) <= threshold:
        return t, False

    h = t[:head]
    tl = t[-tail:]
    # count what we cut, in the units we slice (code points)
    cut = len(t) - head - tail
    marker = "\n\n...[中间省略 %d 字符]...\n\n" % cut
    out = h + marker + tl
    # guarantee we never returned something longer than the input
    if len(out) >= len(t):
        out = t[:threshold] + "\n...[已截断]"
    return out, True


def prune_tool_result(tool, args, text):
    """Store the original and return the pruned version plus its reference id."""
    raw_id, _ = store_raw(tool, args, text)
    pruned, changed = prune(text)
    if changed:
        pruned = pruned + "\n\n[原文 %d 字符，已存为 %s，需要时可 read_file]" % (len(text), raw_id)
    return pruned, changed, raw_id


def load_raw(raw_id):
    ensure()
    path = os.path.join(RAW_DIR, raw_id + ".txt")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def stats():
    ensure()
    files = [f for f in os.listdir(RAW_DIR) if f.endswith(".txt")]
    total = 0
    for f in files:
        try:
            total += os.path.getsize(os.path.join(RAW_DIR, f))
        except Exception:
            pass
    return {"raw_files": len(files), "raw_bytes": total}


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        s = stats()
        print("raw 文件 %d 个，共 %.1f KB" % (s["raw_files"], s["raw_bytes"] / 1024))
        sys.exit(0)

    # self-test
    short = "hello"
    assert prune(short) == (short, False)

    long_text = "A" * 5000 + "ERROR: something failed at the end"
    out, changed = prune(long_text)
    assert changed
    assert len(out) <= THRESHOLD + 100, "pruned length %d" % len(out)
    assert out.startswith("AAAA")
    assert "ERROR: something failed" in out, "tail must survive"
    assert "中间省略" in out
    print("threshold=%d head=%d tail=%d" % (THRESHOLD, HEAD, TAIL))
    print("5004 -> %d chars" % len(out))
    print("head kept :", out[:20])
    print("tail kept :", out[-40:])
    print("OK")
