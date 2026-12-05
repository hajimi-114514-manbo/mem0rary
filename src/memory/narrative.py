# narrative.py - narrative memory for the novel-reading profile
#
# Code tasks remember decisions and facts. Long-form reading remembers something
# else: where the reader is, who is present, what is unresolved, and -- crucially
# -- the gap between what the READER knows and what a CHARACTER knows. That gap
# is where most of a novel's tension lives, and conflating the two makes an
# assistant either spoil or contradict itself.
#
# Layers, mirroring the code-side design:
#   L0  narrative.py state      READ / SCENE / CAST / CONFLICT / LAST
#   L1  entities.json           characters with VERSIONED relations
#   L1.5 foreshadows.json       planted / resolved, checked every block
#   L2  events/<book>/<ch>.md   the source text, append-only, never rewritten
#   L3  index                   entity + event anchors, not chapter numbers
#
# Two rules worth stating because both are easy to violate:
#   * relations are appended with `since`, never overwritten -- "trust" becoming
#     "shaken" is a change, not a replacement
#   * reader knowledge and character knowledge are separate fields
import json
import os
import re
from datetime import datetime

BASE = r"D:\Tools\bonsai-agent"
MEM = os.path.join(BASE, "data", "memory")

STATE_MD = os.path.join(MEM, "narrative.md")
ENTITIES = os.path.join(MEM, "entities.json")
FORESHADOWS = os.path.join(MEM, "foreshadows.json")
SOURCE_DIR = os.path.join(MEM, "events")

# Narrative memory is per-session for the same reason decisions are: two people
# can read two different books, or read the same book from different positions,
# and neither must inherit the other's scene card or foreshadow state.
_ACTIVE_SESSION = None


def session_dir(session_id=None):
    sid = session_id or _ACTIVE_SESSION
    if not sid:
        return MEM
    return os.path.join(MEM, "sessions", sid)


def set_session(session_id):
    """Point narrative storage at one session's directory."""
    global STATE_MD, ENTITIES, FORESHADOWS, SOURCE_DIR, _ACTIVE_SESSION
    _ACTIVE_SESSION = session_id or None
    d = session_dir()
    os.makedirs(d, exist_ok=True)
    STATE_MD = os.path.join(d, "narrative.md")
    ENTITIES = os.path.join(d, "entities.json")
    FORESHADOWS = os.path.join(d, "foreshadows.json")
    SOURCE_DIR = os.path.join(d, "events")
    return d


def active_session():
    return _ACTIVE_SESSION

# Budget-facing caps, matching profiles.py[novel]
STATE_CHAR_CAP = 900          # ~500 tokens of CJK
ENTITY_CHAR_CAP = 900         # ~500 tokens
FORESHADOW_TOKENS = 400       # ~600 CJK chars
BLOCK_CHARS = 1500            # ~2500 tokens of CJK, the source block itself


def ensure():
    os.makedirs(MEM, exist_ok=True)
    os.makedirs(SOURCE_DIR, exist_ok=True)


# ============================================================ L0 narrative card
DEFAULT_STATE = """READ: （未开始）
SCENE: —
CAST: —
CONFLICT: —
LAST: —"""


def read_state():
    ensure()
    if not os.path.exists(STATE_MD):
        write_state(DEFAULT_STATE)
        return DEFAULT_STATE
    with open(STATE_MD, "r", encoding="utf-8") as f:
        return f.read()


def write_state(text):
    ensure()
    with open(STATE_MD, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def parse_state(text=None):
    text = text if text is not None else read_state()
    out = {}
    for ln in text.splitlines():
        m = re.match(r"^\s*(READ|SCENE|CAST|CONFLICT|LAST)\s*[:：]\s*(.*)$",
                     ln, re.I)
        if m:
            out[m.group(1).lower()] = m.group(2).strip()
    return out


def set_state(read=None, scene=None, cast=None, conflict=None, last=None):
    cur = parse_state()
    for key, val in (("read", read), ("scene", scene), ("cast", cast),
                     ("conflict", conflict), ("last", last)):
        if val is not None:
            cur[key] = str(val).replace("\n", " ")[:140]
    write_state("READ: %s\nSCENE: %s\nCAST: %s\nCONFLICT: %s\nLAST: %s\n" % (
        cur.get("read", "—"), cur.get("scene", "—"),
        cur.get("cast", "—"), cur.get("conflict", "—"),
        cur.get("last", "—")))
    return cur


# ============================================================== L1 entity cards
def load_entities():
    ensure()
    if not os.path.exists(ENTITIES):
        return {}
    try:
        with open(ENTITIES, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_entities(d):
    ensure()
    with open(ENTITIES, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def upsert_entity(name, traits=None, knowledge=None, unknown_to_character=None):
    """Create or refine one character card.

    traits/knowledge are unioned, never replaced -- a trait seen in chapter 3 is
    still true in chapter 20 unless something says otherwise.
    """
    ensure()
    d = load_entities()
    e = d.get(name) or {"traits": [], "relations": [], "knowledge": [],
                        "unknown_to_character": []}

    for key, incoming in (("traits", traits), ("knowledge", knowledge),
                          ("unknown_to_character", unknown_to_character)):
        have = set(e.get(key) or [])
        for item in (incoming or []):
            item = str(item).strip()
            if item:
                have.add(item)
        e[key] = sorted(have)[:24]

    d[name] = e
    save_entities(d)
    return e


def add_relation(src, dst, rtype, status, since, evidence=None):
    """Append a relation state change.

    Relations are versioned on purpose: 林夏→陈默 going from 信任 to 动摇 is a
    transition the reader needs to see, and overwriting the old row destroys the
    information that it changed.
    """
    ensure()
    d = load_entities()
    e = d.get(src) or {"traits": [], "relations": [], "knowledge": [],
                       "unknown_to_character": []}
    rels = e.setdefault("relations", [])

    row = {"with": dst, "type": rtype, "status": status, "since": since}
    if evidence:
        row["evidence"] = evidence

    # supersede the previous state with the same target+type by marking it closed
    for r in rels:
        if r.get("with") == dst and r.get("type") == rtype and not r.get("until"):
            r["until"] = since

    rels.append(row)
    e["relations"] = rels[-30:]
    d[src] = e
    save_entities(d)
    return row


def current_relations(name):
    """Only the live row per (with, type) -- the ones a reader would call true now."""
    e = load_entities().get(name) or {}
    live = {}
    for r in e.get("relations") or []:
        if r.get("until"):
            continue
        live[(r.get("with"), r.get("type"))] = r
    return list(live.values())


# ====================================================== L1.5 foreshadow tracking
def load_foreshadows():
    ensure()
    if not os.path.exists(FORESHADOWS):
        return {}
    try:
        with open(FORESHADOWS, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_foreshadows(d):
    ensure()
    with open(FORESHADOWS, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


def next_fid(data):
    nums = [int(k[2:]) for k in data if re.match(r"^F-\d+$", k)]
    return "F-%03d" % ((max(nums) + 1) if nums else 1)


def plant_foreshadow(desc, planted, hint=None):
    d = load_foreshadows()
    fid = next_fid(d)
    d[fid] = {"desc": desc, "planted": planted,
              "status": "unresolved", "hint": hint or ""}
    save_foreshadows(d)
    return fid


def resolve_foreshadow(fid, resolved_at, payoff=None):
    d = load_foreshadows()
    if fid not in d:
        return None
    d[fid]["status"] = "resolved"
    d[fid]["resolved_at"] = resolved_at
    if payoff:
        d[fid]["payoff"] = payoff
    save_foreshadows(d)
    return d[fid]


def unresolved():
    return {k: v for k, v in load_foreshadows().items()
            if v.get("status") == "unresolved"}


# ============================================================= L2 source blocks
def append_block(book, chapter, text, read_mark=None):
    """Append one source block, verbatim and immutable.

    This is the evidence anchor. If a character card or a foreshadow judgement
    later turns out wrong, the original text is the only thing that can be
    re-read to fix it -- so it is never summarised in place.
    """
    ensure()
    safe_book = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", book or "book")[:40]
    d = os.path.join(SOURCE_DIR, safe_book)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "%s.md" % (chapter or "unmarked"))

    stamp = datetime.now().strftime("%H:%M")
    head = "\n## %s %s\n" % (stamp, read_mark or "")
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(head)
        f.write(text.strip())
        f.write("\n")
    return path


def count_blocks(book):
    safe_book = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", book or "book")[:40]
    d = os.path.join(SOURCE_DIR, safe_book)
    if not os.path.isdir(d):
        return 0
    n = 0
    for fn in os.listdir(d):
        if fn.endswith(".md"):
            try:
                with open(os.path.join(d, fn), "r", encoding="utf-8") as f:
                    n += sum(1 for ln in f if ln.startswith("## "))
            except Exception:
                pass
    return n


def split_blocks(text, chars=BLOCK_CHARS):
    """Split source text into reading blocks by paragraph, not by character count.

    A hard character cut lands mid-sentence and makes the model re-read from a
    broken start; accumulating whole paragraphs keeps every block start at a
    natural boundary.
    """
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    out, buf = [], ""
    for p in paras:
        if buf and len(buf) + len(p) + 1 > chars:
            out.append(buf.strip())
            buf = p
        else:
            buf = (buf + "\n\n" + p) if buf else p
    if buf.strip():
        out.append(buf.strip())
    return out


# ====================================================== prompt assembly helpers
def state_card(tier="design"):
    text = read_state().strip()
    cap = STATE_CHAR_CAP if tier == "design" else STATE_CHAR_CAP // 2
    return text[:cap]


def entity_block(names, tier="design"):
    """Cards for the entities present in this block only.

    Novel mode does not search broadly: the block fixes the cast, so the only
    cards worth spending tokens on are those characters.
    """
    d = load_entities()
    lines = []
    for n in names:
        e = d.get(n)
        if not e:
            continue
        rels = current_relations(n)
        rel_txt = "; ".join(
            "%s(%s):%s@%s" % (r.get("with"), r.get("type"),
                              r.get("status"), r.get("since"))
            for r in rels[:4])
        parts = [n]
        if e.get("traits"):
            parts.append("性格=" + "/".join(e["traits"][:5]))
        if rel_txt:
            parts.append("关系=" + rel_txt)
        if e.get("knowledge"):
            parts.append("已知=" + "/".join(e["knowledge"][:5]))
        if e.get("unknown_to_character"):
            parts.append("未知=" + "/".join(e["unknown_to_character"][:5]))
        lines.append("· " + " | ".join(parts))

    text = "\n".join(lines)
    cap = ENTITY_CHAR_CAP if tier == "design" else ENTITY_CHAR_CAP // 2
    return text[:cap]


def foreshadow_block(tier="design"):
    u = unresolved()
    if not u:
        return ""
    lines = ["%s %s（埋于 %s）" % (k, v.get("desc", ""), v.get("planted", "?"))
             for k, v in sorted(u.items())]
    text = "\n".join("· " + ln for ln in lines)
    cap = FORESHADOW_TOKENS * 2 if tier == "design" else FORESHADOW_TOKENS
    return text[:cap]


def entity_names_in(text, known=None):
    """Which known entities appear in this block -- the retrieval key."""
    d = known if known is not None else load_entities()
    return [n for n in d if n and n in text]


if __name__ == "__main__":
    import shutil
    tmp = os.path.join(BASE, "data", "_narr_test")
    shutil.rmtree(tmp, ignore_errors=True)
    MEM = tmp
    STATE_MD = os.path.join(tmp, "narrative.md")
    ENTITIES = os.path.join(tmp, "entities.json")
    FORESHADOWS = os.path.join(tmp, "foreshadows.json")
    SOURCE_DIR = os.path.join(tmp, "events")
    ensure()

    print("=== 状态卡 ===")
    set_state(read="第12章第3段", scene="医院走廊，深夜", cast="林夏、陈默",
              conflict="发现隐瞒诊断书", last="陈默转身离开")
    print(read_state())

    print("=== 人物卡（关系版本化）===")
    upsert_entity("林夏", traits=["克制", "敏感"], knowledge=["知道陈默隐瞒病情"],
                  unknown_to_character=["陈默已确诊"])
    add_relation("林夏", "陈默", "恋人", "信任", "第1章")
    add_relation("林夏", "陈默", "恋人", "信任动摇", "第12章")
    print("  当前关系:", current_relations("林夏"))
    print("  全部关系数:", len(load_entities()["林夏"]["relations"]))

    print("=== 伏笔 ===")
    f1 = plant_foreshadow("抽屉里的药瓶", "第3章", "诊断书线索")
    f2 = plant_foreshadow("母亲的旧照片", "第1章")
    resolve_foreshadow(f2, "第9章", "照片背面有地址")
    print("  未解决:", list(unresolved()))

    print("=== 分块 ===")
    novel = "\n\n".join("这是第%d段落，内容大概两百字。" % i * 20
                        for i in range(6))
    blocks = split_blocks(novel, chars=600)
    print("  块数:", len(blocks), "各块长度:", [len(b) for b in blocks])

    shutil.rmtree(tmp, ignore_errors=True)
    print("\nOK")
