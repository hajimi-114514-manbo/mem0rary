# reader.py - incremental long-text reader driven by the model, not the user
#
# The scene profile is chosen by the MODEL, not by a dropdown. Why: whether a
# task needs "novel" shape depends on what the task is, and only the model reads
# the task. A user-facing switch also forces the user to understand an internal
# budgeting decision, which is not their job.
#
# How the model decides:
#   The tool is called `read_long_text`. When the user asks about a large text
#   file, the model calls it; the harness then serves ONE block at a time and
#   points the profile at "novel" for the remainder of the turn. Nothing is
#   automatic from the filename alone -- a .txt file could be a config dump.
#
# The loop per block:
#   read block -> return text + narrative state -> model summarises ->
#   next call returns the next block
#
# State lives on disk so a reading session can resume after a restart, and the
# source text is appended to events/ verbatim so any bad extraction is
# recoverable from the original.
import os
import re

import narrative as nv

# Where reading cursors live: one entry per book/file.
CURSOR_PATH = os.path.join(nv.MEM, "read_cursor.json")


def set_session(session_id):
    """Reading position is per-session: each conversation reads its own book."""
    global CURSOR_PATH
    if session_id:
        d = os.path.join(nv.MEM, "sessions", session_id)
        os.makedirs(d, exist_ok=True)
        CURSOR_PATH = os.path.join(d, "read_cursor.json")
    else:
        CURSOR_PATH = os.path.join(nv.MEM, "read_cursor.json")
    return CURSOR_PATH


def _load_cursor():
    import json
    if not os.path.exists(CURSOR_PATH):
        return {}
    try:
        with open(CURSOR_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cursor(d):
    import json
    nv.ensure()
    with open(CURSOR_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def _book_key(path):
    return os.path.basename(path or "book")


def _read_source(path):
    for enc in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read(), enc
        except UnicodeDecodeError:
            continue
        except Exception:
            return None, None
    return None, None


def open_text(path, reset=False):
    """Load a file into blocks and return (blocks, meta).

    Blocks are computed fresh each time from the file rather than cached: the
    file may have changed, and recomputing is cheap relative to an inference
    call. Only the CURSOR is persisted.
    """
    if not os.path.isfile(path):
        return None, {"ok": False, "error": "文件不存在：%s" % path}

    text, enc = _read_source(path)
    if text is None:
        return None, {"ok": False, "error": "无法读取（编码不支持）"}

    blocks = nv.split_blocks(text, chars=nv.BLOCK_CHARS)
    if not blocks:
        return None, {"ok": False, "error": "文件为空"}

    key = _book_key(path)
    cur = _load_cursor()
    if reset or key not in cur:
        cur[key] = {"path": path, "pos": 0, "total": len(blocks),
                    "encoding": enc}
        _save_cursor(cur)

    return blocks, {"ok": True, "total": len(blocks), "encoding": enc,
                    "book": key, "chars": len(text)}


def next_block(path):
    """Return (block_text, meta) for the next unread block.

    meta carries `done` when the file is exhausted, so the caller can stop the
    loop instead of asking for a block that does not exist.
    """
    blocks, info = open_text(path)
    if not info.get("ok"):
        return "", info

    key = info["book"]
    cur = _load_cursor()
    st = cur.get(key) or {"pos": 0}
    pos = int(st.get("pos", 0))

    if pos >= len(blocks):
        return "", {"ok": True, "done": True, "pos": pos,
                    "total": len(blocks), "book": key}

    text = blocks[pos]
    pos += 1
    st.update({"pos": pos, "total": len(blocks), "path": path})
    cur[key] = st
    _save_cursor(cur)

    # append verbatim: the evidence anchor for any later mis-extraction
    nv.append_block(key, "block-%03d" % pos, text,
                    read_mark="pos %d/%d" % (pos, len(blocks)))

    # reader progress also drives the L0 narrative card
    try:
        nv.set_state(read="%s 第 %d/%d 块" % (key, pos, len(blocks)))
    except Exception:
        pass

    return text, {"ok": True, "done": pos >= len(blocks), "pos": pos,
                  "total": len(blocks), "book": key, "block_chars": len(text)}


def progress(path=None):
    """Reading progress, for the status line and for resuming."""
    cur = _load_cursor()
    if path:
        key = _book_key(path)
        return cur.get(key) or {}
    return cur


def reset(path):
    key = _book_key(path)
    cur = _load_cursor()
    if key in cur:
        cur[key]["pos"] = 0
        _save_cursor(cur)
    return cur.get(key) or {}


def prompt_block(path, tier="design"):
    """The source block plus its supporting cards, sized for the novel profile.

    Returns (text, meta). When the file is exhausted the text is empty and
    meta.done is True.
    """
    text, meta = next_block(path)
    if not meta.get("ok") or meta.get("done"):
        return "", meta

    # only the characters present in THIS block matter; broad retrieval is
    # wasted budget in a streaming read
    names = nv.entity_names_in(text)
    parts = []
    card = nv.state_card(tier)
    if card:
        parts.append("[NARRATIVE]\n" + card)
    ents = nv.entity_block(names, tier)
    if ents:
        parts.append("[CAST]\n" + ents)
    fore = nv.foreshadow_block(tier)
    if fore:
        parts.append("[UNRESOLVED]\n" + fore)
    parts.append("[TEXT]\n" + text)

    return "\n\n".join(parts), meta


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("usage: reader.py <text-file>")
        sys.exit(0)

    p = sys.argv[1]
    blocks, info = open_text(p, reset=True)
    print("总块数:", info.get("total"), "| 编码:", info.get("encoding"))
    for i in range(3):
        b, m = next_block(p)
        if m.get("done") and not b:
            print("读完")
            break
        print("  第%d块 %d 字: %r..." % (m["pos"], m["block_chars"], b[:40]))
    print("进度:", progress(p))
