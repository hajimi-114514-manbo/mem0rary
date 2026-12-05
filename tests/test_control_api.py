# test_control_api.py - exercise every control endpoint
#
# Run against a live server: python test_control_api.py [port]
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
BASE = "http://127.0.0.1:%d" % PORT


def call(method, path, body=None, timeout=30):
    # percent-encode the path: a raw CJK query string makes urllib raise
    # UnicodeEncodeError before the request is even sent
    parts = urllib.parse.urlsplit(path)
    path = urllib.parse.urlunsplit((
        parts.scheme, parts.netloc,
        urllib.parse.quote(parts.path, safe="/"),
        urllib.parse.quote(parts.query, safe="=&"), ""))
    url = BASE + path
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))
    except Exception as e:
        return 0, {"ok": False, "error": repr(e)}


def wait_job(jid, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        code, j = call("GET", "/jobs/" + jid)
        if code == 200:
            st = j["data"]["state"]
            if st in ("done", "error", "cancelled"):
                return st, j["data"]
        time.sleep(1.5)
    return "timeout", None


def show(label, code, obj, brief=True):
    ok = obj.get("ok")
    mark = "OK " if ok else "ERR"
    print("  [%s] %-34s %d" % (mark, label, code))
    if not ok:
        print("        %s" % str(obj.get("error"))[:180])
        return
    if brief:
        d = obj.get("data")
        if isinstance(d, dict):
            keys = list(d.keys())[:6]
            print("        data keys: %s" % ", ".join(keys))
        elif isinstance(d, list):
            print("        list len: %d" % len(d))


def main():
    print("=== Bonsai control API test (port %d) ===" % PORT)
    fails = []

    # --- reads
    for path, label in [
        ("/health", "GET /health"),
        ("/status", "GET /status"),
        ("/models", "GET /models"),
        ("/sessions", "GET /sessions"),
        ("/memory/state", "GET /memory/state"),
        ("/memory/decisions", "GET /memory/decisions"),
        ("/reviews", "GET /reviews"),
        ("/jobs", "GET /jobs"),
        ("/memory/search?q=预算", "GET /memory/search"),
        ("/nope", "GET /nope (expect 404)"),
    ]:
        code, obj = call("GET", path)
        expect_404 = "expect 404" in label
        if expect_404:
            good = code == 404
            print("  [%s] %-34s %d" % ("OK " if good else "ERR", label, code))
            if not good:
                fails.append(label)
        else:
            show(label, code, obj)
            if code != 200 or not obj.get("ok"):
                fails.append(label)

    # --- status detail
    code, obj = call("GET", "/status")
    if obj.get("ok"):
        d = obj["data"]
        print("\n  status detail:")
        print("    active model : %s" % d["models"]["active"])
        print("    vram         : %s MiB" % d["models"]["vram_used_mib"])
        print("    decisions    : %d" % d["memory"]["active_decisions"])
        print("    sessions     : %d" % d["sessions"])
        print("    tools        : %s" % ", ".join(d["tools"]))
        print("    jobs running : %d" % d["jobs"]["running"])

    # --- writes
    print("\n=== write endpoints ===")
    code, obj = call("POST", "/memory/event", {"text": "控制接口自检", "role": "test"})
    show("POST /memory/event", code, obj)
    if not obj.get("ok"):
        fails.append("/memory/event")

    code, obj = call("POST", "/memory/decision", {
        "topic": "测试项", "value": "自检通过", "topic_key": "test.selftest"})
    show("POST /memory/decision", code, obj)
    if not obj.get("ok"):
        fails.append("/memory/decision")

    # rejection path: multi-dimension value must be refused
    code, obj = call("POST", "/memory/decision", {
        "topic": "坏数据", "value": "预算30万；日期1月1日", "topic_key": "bad.multi"})
    good = (not obj.get("ok")) and "rejected" in str(obj.get("error", ""))
    print("  [%s] %-34s %d" % ("OK " if good else "ERR", "reject multi-dimension", code))
    if not good:
        fails.append("reject multi-dimension")

    # --- jobs
    print("\n=== job endpoints ===")
    code, s = call("GET", "/status")
    active = (s.get("data") or {}).get("models", {}).get("active")
    if active != "bonsai":
        print("  [SKIP] task job: active model is %r, not a coding agent" % active)
        print("         switch to bonsai first to exercise the agent loop")
        fails.append("task job skipped (wrong model)")
        active = None

    code, obj = call("POST", "/task", {"task": "统计 D:\\Tools\\bonsai-agent\\src 下有多少个 .py 文件"}) if active == "bonsai" else (0, {"ok": False, "skip": True})
    if obj.get("skip"):
        pass
    elif obj.get("ok"):
        jid = obj["data"]["job"]
        print("  submitted task job: %s" % jid)
        st, jd = wait_job(jid, timeout=240)
        print("  job state: %s" % st)
        if jd and st == "done":
            res = jd.get("result") or {}
            print("  answer: %s" % (res.get("answer") or "")[:120])
            print("  steps : %d" % len(res.get("steps") or []))
        else:
            fails.append("task job")
            if jd:
                print("  error: %s" % str(jd.get("error"))[:300])
    else:
        print("  [ERR] POST /task  %s" % obj.get("error"))
        fails.append("POST /task")

    print("\n" + "=" * 46)
    if fails:
        print("FAILED: %s" % ", ".join(fails))
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
