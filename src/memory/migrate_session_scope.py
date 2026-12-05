# migrate_session_scope.py - move global task memory into the right session
#
# Before this change every session shared one set of task files under
# data/memory/: decisions.json, facts.json, state.md, index.md, events/,
# entities.json, foreshadows.json, narrative.md, pending_reviews.json,
# read_cursor.json.
#
# That meant conclusions from one project leaked into unrelated conversations.
# Now each of those lives under data/memory/sessions/<session_id>/.
#
# What stays global (deliberately):
#   key_aliases.json  how topic keys normalise -- tool knowledge
#   pressure.json     context-window pressure -- machine state
#
# This script does NOT guess which session the old files belonged to. Guessing
# wrong is worse than leaving them: the legacy copies stay where they are and are
# simply no longer read, so nothing is lost. Pass --assign <session_id> to adopt
# them into one session explicitly.
import argparse
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))       # .../src/memory
ROOT = os.path.dirname(os.path.dirname(HERE))           # repo root
MEM = os.path.join(ROOT, "data", "memory")

# file -> is the entry a directory?
TASK_FILES = {
    "decisions.json": False,
    "facts.json": False,
    "state.md": False,
    "index.md": False,
    "entities.json": False,
    "foreshadows.json": False,
    "narrative.md": False,
    "pending_reviews.json": False,
    "read_cursor.json": False,
    "events": True,
}


def _size(path):
    if os.path.isdir(path):
        return sum(os.path.getsize(os.path.join(path, f))
                   for f in os.listdir(path)
                   if os.path.isfile(os.path.join(path, f)))
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def report():
    print("legacy global task memory under %s\n" % MEM)
    total = 0
    for name in TASK_FILES:
        p = os.path.join(MEM, name)
        if os.path.exists(p):
            n = _size(p)
            total += n
            kind = "dir " if TASK_FILES[name] else "file"
            print("  %s %-22s %8.1f KB" % (kind, name, n / 1024))
    print("\n  total %.1f KB" % (total / 1024))

    print("\nglobal (shared on purpose):")
    for name in ("key_aliases.json", "pressure.json"):
        p = os.path.join(MEM, name)
        if os.path.exists(p):
            print("  file %-22s %8.1f KB" % (name, _size(p) / 1024))

    sess_root = os.path.join(MEM, "sessions")
    if os.path.isdir(sess_root):
        dirs = sorted(os.listdir(sess_root))
        print("\nsessions with their own memory: %d" % len(dirs))
        for d in dirs[:10]:
            full = os.path.join(sess_root, d)
            n = sum(_size(os.path.join(full, f)) for f in os.listdir(full)) \
                if os.path.isdir(full) else 0
            print("  %-28s %7.1f KB" % (d, n / 1024))
    else:
        print("\nno per-session memory yet")


def assign(session_id):
    """Copy the legacy files into one session directory."""
    dest = os.path.join(MEM, "sessions", session_id)
    os.makedirs(dest, exist_ok=True)
    moved = []
    for name, is_dir in TASK_FILES.items():
        src = os.path.join(MEM, name)
        if not os.path.exists(src):
            continue
        dst = os.path.join(dest, name)
        if os.path.exists(dst):
            print("  skip %s (already present)" % name)
            continue
        if is_dir:
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        moved.append(name)

    print("copied %d item(s) into %s" % (len(moved), dest))
    for m in moved:
        print("  + %s" % m)
    print("\nthe legacy copies are left in place and are no longer read.")
    print("delete them manually once the session looks right.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--assign", metavar="SESSION_ID",
                    help="adopt the legacy files into this session")
    args = ap.parse_args()

    if args.assign:
        assign(args.assign)
    else:
        report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
