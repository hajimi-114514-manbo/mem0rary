# session.py - append-only JSONL session log with resume
#
# Borrowed from @deepseek-ai/dsh-session-persistence-jsonl: one JSON object per
# line, append-only, so a crashed run leaves a readable prefix and any later
# reader can replay the exact history. Unlike DSH we keep it deliberately
# small: no projection cache, no segment sharing, just append + fold.
#
# Layout
#   data/sessions/<session-id>.jsonl     one event per line
#   data/sessions/<session-id>.meta.json created/cwd/task summary
import json
import os
import time
import uuid
from datetime import datetime

BASE = r"D:\Tools\bonsai-agent"
SESS_DIR = os.path.join(BASE, "data", "sessions")


def ensure():
    os.makedirs(SESS_DIR, exist_ok=True)


def new_session_id():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return "%s-%s" % (stamp, uuid.uuid4().hex[:6])


def path_for(session_id):
    return os.path.join(SESS_DIR, session_id + ".jsonl")


def meta_for(session_id):
    return os.path.join(SESS_DIR, session_id + ".meta.json")


class Session:
    """Append-only event log. Every mutation is one line, flushed immediately."""

    def __init__(self, session_id=None, cwd=None):
        ensure()
        self.id = session_id or new_session_id()
        self.cwd = cwd or os.getcwd()
        self.path = path_for(self.id)
        self.meta_path = meta_for(self.id)
        self._events = []
        if os.path.exists(self.path):
            self._load()

    # --- persistence
    def _load(self):
        self._events = []
        with open(self.path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._events.append(json.loads(line))
                except Exception:
                    # a torn tail line is expected after a crash; skip it
                    continue

    def append(self, kind, **fields):
        ev = {"seq": len(self._events), "ts": time.time(), "kind": kind}
        ev.update(fields)
        self._events.append(ev)
        with open(self.path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            f.flush()
        return ev

    @property
    def title(self):
        """Human label. Falls back to the first user line, then the id tail."""
        m = self.read_meta()
        if m.get("title"):
            return m["title"]
        users = [e for e in self._events if e.get("kind") == "user"]
        if users:
            t = (users[0].get("text") or "").strip().splitlines()
            if t and t[0].strip():
                return t[0].strip()[:60]
        return self.id[-13:]

    @property
    def archived(self):
        return bool(self.read_meta().get("archived"))

    def rename(self, new_title):
        """Set a display title. Empty string clears it back to the derived one."""
        t = (new_title or "").strip()[:80]
        self.write_meta(title=t)
        return self.title

    def set_archived(self, flag=True):
        self.write_meta(archived=bool(flag))
        return self.archived

    def write_meta(self, **fields):
        meta = {"session_id": self.id, "cwd": self.cwd,
                "created": datetime.now().isoformat(timespec="seconds")}
        if os.path.exists(self.meta_path):
            try:
                with open(self.meta_path, "r", encoding="utf-8") as f:
                    meta.update(json.load(f))
            except Exception:
                pass
        meta.update(fields)
        with open(self.meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        return meta

    def read_meta(self):
        if not os.path.exists(self.meta_path):
            return {}
        try:
            with open(self.meta_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    # --- queries
    @property
    def events(self):
        return list(self._events)

    def of_kind(self, *kinds):
        return [e for e in self._events if e.get("kind") in kinds]

    def last_seq(self):
        return len(self._events) - 1

    # --- derived views
    def history_messages(self, max_turns=6):
        """Rebuild a message list for the model from logged events.

        Only user turns and assistant answers are replayed; tool traffic is kept
        out of the replayed window because the state card and event log already
        carry what mattered. This is what keeps a 4K window viable across
        sessions.
        """
        msgs = []
        for ev in self._events:
            k = ev.get("kind")
            if k == "user":
                msgs.append({"role": "user", "content": ev.get("text", "")})
            elif k == "assistant":
                msgs.append({"role": "assistant", "content": ev.get("text", "")})
        if max_turns and len(msgs) > max_turns * 2:
            msgs = msgs[-max_turns * 2:]
        return msgs

    def summary_line(self):
        meta = self.read_meta()
        users = [e for e in self._events if e.get("kind") == "user"]
        first = users[0].get("text", "")[:60] if users else "(empty)"
        return "%s  %s  %s" % (self.id,
                               meta.get("created", "?"),
                               first.replace("\n", " "))


def list_sessions(limit=20, include_archived=True):
    ensure()
    items = []
    for name in os.listdir(SESS_DIR):
        if not name.endswith(".jsonl"):
            continue
        sid = name[:-6]
        p = os.path.join(SESS_DIR, name)
        try:
            mtime = os.path.getmtime(p)
            size = os.path.getsize(p)
        except Exception:
            continue
        items.append((mtime, sid, size))
    items.sort(reverse=True)
    out = []
    for mtime, sid, size in items:
        s = Session(sid)
        meta = s.read_meta()
        archived = bool(meta.get("archived"))
        if include_archived is False and archived:
            continue
        out.append({
            "id": sid,
            "title": s.title,
            "archived": archived,
            # which model produced this session. Memory is partitioned per model,
            # so the UI filters the list by it; a session without meta predates
            # partitioning and belongs to whatever the user was running then.
            "model": (meta.get("model") or "").strip(),
            "when": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
            "bytes": size,
            "events": len(s.events),
            "first": s.summary_line().split("  ", 2)[-1],
        })
        if len(out) >= limit:
            break
    return out


def archive_dir():
    d = os.path.join(SESS_DIR, "archived")
    os.makedirs(d, exist_ok=True)
    return d


def latest_session():
    items = list_sessions(1)
    return items[0]["id"] if items else None


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "list":
        rows = list_sessions()
        if not rows:
            print("(no sessions)")
        for r in rows:
            print("  %-22s %s  %5d events  %s"
                  % (r["id"], r["when"], r["events"], r["first"]))
    elif cmd == "new":
        s = Session()
        print(s.id)
    elif cmd == "show" and len(sys.argv) > 2:
        s = Session(sys.argv[2])
        for e in s.events:
            print("[%3d] %-10s %s" % (e["seq"], e["kind"],
                                      json.dumps({k: v for k, v in e.items()
                                                  if k not in ("seq", "ts", "kind")},
                                                 ensure_ascii=False)[:120]))
