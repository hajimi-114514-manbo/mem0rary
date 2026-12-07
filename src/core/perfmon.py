"""性能指标采集：Prompt Eval / Decode / TTFT / 记忆注入量。

评审把「统一性能监控」列为第一优先级，理由是：现在的优化方向缺乏依据——
不知道慢在哪里，就不知道该优化什么。这个判断是对的，而代码里确实一行计时都没有。

设计上不引入外部依赖，也不改变控制流：在已有的流式循环里插几个 perf_counter，
把结果累加到一个模块级记录器，由 UI 读取显示。
"""
import json
import os
import time
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))     # src/core
ROOT = os.path.dirname(os.path.dirname(HERE))          # repo root
LOG_PATH = os.path.join(ROOT, "data", "perf", "requests.jsonl")

# 最近若干次请求留在内存里，供状态栏显示
_RECENT = deque(maxlen=50)


def _ensure_dir():
    d = os.path.dirname(LOG_PATH)
    if d:
        os.makedirs(d, exist_ok=True)


class RequestTimer:
    """Measure one request end to end.

    用法：
        t = RequestTimer(prompt_tokens=...)
        t.mark_first_token()      # 收到第一个 delta 时
        t.finish(usage)           # 流结束时，usage 里带 completion_tokens

    记录四类数据，对应评审提出的四个问题：
        prompt_eval_ms   输入处理耗时 —— 模型读输入有多慢
        decode_ms        生成耗时     —— 逐 token 输出有多慢
        ttft_ms          首 token 延迟 —— 用户等多久看到第一个字
        memory_tokens    记忆注入量   —— 有多少输入是记忆带来的
    """

    def __init__(self, prompt_tokens=None, memory_tokens=None,
                 retrieval_ms=None, session_id=None, profile=None):
        self.t0 = time.perf_counter()
        self.first_token_at = None
        self.prompt_tokens = prompt_tokens
        self.memory_tokens = memory_tokens
        self.retrieval_ms = retrieval_ms
        self.session_id = session_id
        self.profile = profile
        self.stream = None

    def mark_first_token(self):
        if self.first_token_at is None:
            self.first_token_at = time.perf_counter()

    def finish(self, usage=None, note=None):
        t_end = time.perf_counter()
        total_ms = (t_end - self.t0) * 1000.0

        usage = usage or {}
        completion = usage.get("completion_tokens")
        prompt = usage.get("prompt_tokens") or self.prompt_tokens

        ttft_ms = None
        if self.first_token_at:
            ttft_ms = (self.first_token_at - self.t0) * 1000.0

        # Server-reported timings beat anything derived on the client, because
        # prompt eval and decode overlap in ways the client cannot separate.
        # llama-server returns them under "timings".
        #
        # When absent (some builds omit it), fall back to client-side arithmetic:
        # time-to-first-token approximates prompt eval, and the remainder is
        # decode. The fallback is labelled in the record so an analysis does not
        # mix measured and derived numbers without knowing which is which.
        timings = usage.get("timings") or {}
        prompt_eval_ms = timings.get("prompt_ms")
        decode_ms = timings.get("predicted_ms")
        prompt_per_sec = timings.get("prompt_per_second")
        decode_per_sec = timings.get("predicted_per_second")
        # speculative decoding acceptance. llama-server reports how many draft
        # tokens were proposed and how many the main model accepted; the ratio is
        # the only honest measure of whether ngram-mod is helping on THIS content.
        # A low ratio means the speculation is pure overhead.
        draft_n = timings.get("draft_n")
        draft_ok = timings.get("draft_n_accepted")
        prompt_n = timings.get("prompt_n")
        cached_n = timings.get("cache_n")
        source = "server"

        if prompt_eval_ms is None and ttft_ms is not None:
            prompt_eval_ms = ttft_ms
            decode_ms = max(0.0, total_ms - ttft_ms)
            source = "derived"
            if completion and decode_ms > 0:
                decode_per_sec = completion / (decode_ms / 1000.0)
            if prompt and prompt_eval_ms > 0:
                prompt_per_sec = prompt / (prompt_eval_ms / 1000.0)

        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "session_id": self.session_id,
            "profile": self.profile,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "memory_tokens": self.memory_tokens,
            "total_ms": round(total_ms, 1),
            "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
            "prompt_eval_ms": round(prompt_eval_ms, 1) if prompt_eval_ms else None,
            "decode_ms": round(decode_ms, 1) if decode_ms else None,
            "prompt_tok_per_sec": round(prompt_per_sec, 1) if prompt_per_sec else None,
            "decode_tok_per_sec": round(decode_per_sec, 2) if decode_per_sec else None,
            "retrieval_ms": round(self.retrieval_ms, 1) if self.retrieval_ms else None,
            "timing_source": source,
            "draft_n": draft_n,
            "draft_accepted": draft_ok,
            "draft_accept_rate": (
                round(draft_ok / draft_n, 3)
                if draft_n else None),
            "cached_tokens": cached_n,
        }
        if note:
            rec["note"] = str(note)[:120]

        record(rec)
        return rec


def record(rec):
    _RECENT.append(rec)
    try:
        _ensure_dir()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass          # 记录失败不能影响请求本身


def recent(n=10):
    return list(_RECENT)[-n:]


def summary(n=20):
    """概括最近若干次请求，用于状态栏一行显示。

    只报三个数：网格速度、首字延迟、记忆占输入的比例。
    例如 "33.2 tok/s · TTFT 0.4s · 记忆 41/1200"
    """
    items = [r for r in _RECENT if r.get("decode_tok_per_sec")][-n:]
    if not items:
        return ""
    spd = sum(r["decode_tok_per_sec"] for r in items) / len(items)
    ttfts = [r["ttft_ms"] for r in items if r.get("ttft_ms")]
    ttft = (sum(ttfts) / len(ttfts) / 1000.0) if ttfts else 0.0
    mem = items[-1].get("memory_tokens") or 0
    pt = items[-1].get("prompt_tokens") or 0
    return "%.1f tok/s · TTFT %.1fs · 记忆 %d/%d" % (spd, ttft, mem, pt)


def load_all():
    """读回全部记录，用于离线分析。"""
    out = []
    if not os.path.exists(LOG_PATH):
        return out
    with open(LOG_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def report(path=None):
    """打印一份文本报告，回答「慢在哪」。"""
    items = load_all()
    if not items:
        print("没有记录")
        return

    def avg(vals):
        vals = [v for v in vals if v]
        return sum(vals) / len(vals) if vals else 0

    print("=" * 58)
    print(" 请求性能记录（%d 次）" % len(items))
    print("=" * 58)
    print()
    print("  %-22s %10s" % ("平均 prompt tokens", "%.0f" % avg([r.get("prompt_tokens") for r in items])))
    print("  %-22s %10s" % ("平均 completion", "%.0f" % avg([r.get("completion_tokens") for r in items])))
    print("  %-22s %10s" % ("平均记忆注入", "%.0f" % avg([r.get("memory_tokens") for r in items])))
    print()
    print("  %-22s %10s" % ("prompt eval 耗时", "%.0f ms" % avg([r.get("prompt_eval_ms") for r in items])))
    print("  %-22s %10s" % ("decode 耗时", "%.0f ms" % avg([r.get("decode_ms") for r in items])))
    print("  %-22s %10s" % ("首 token 延迟", "%.0f ms" % avg([r.get("ttft_ms") for r in items])))
    print("  %-22s %10s" % ("总耗时", "%.0f ms" % avg([r.get("total_ms") for r in items])))
    print()
    print("  %-22s %10s" % ("prompt 吞吐", "%.1f tok/s" % avg([r.get("prompt_tok_per_sec") for r in items])))
    print("  %-22s %10s" % ("decode 吞吐", "%.1f tok/s" % avg([r.get("decode_tok_per_sec") for r in items])))

    # 投机解码的接受率——决定 ngram-mod 在这一轮是否真的有用
    drafts = [r.get("draft_n") for r in items if r.get("draft_n")]
    if drafts:
        proposed = sum(drafts)
        accepted = sum(r.get("draft_accepted") or 0 for r in items)
        rate = accepted / proposed if proposed else 0.0
        print()
        print("  %-22s %10d" % ("投机草稿数", proposed))
        print("  %-22s %10d" % ("被接受数", accepted))
        print("  %-22s %9.1f%%" % ("接受率", rate * 100))
        if rate < 0.3:
            print("  → 接受率偏低，投机解码对这批内容基本是开销")
        elif rate > 0.9:
            print("  → 接受率接近 100%%：输出与之前某次几乎完全相同，")
            print("    此时提速可达数倍（实测 27.7 → 92.2 tok/s）。")
            print("    这不是「重复输出有收益」，而是「完全相同的输出」")
        elif rate > 0.6:
            print("  → 接受率高，投机解码在这批内容上确实有效")
    else:
        print()
        print("  %-22s %10s" % ("投机草稿数", "0（未触发）"))
        print("  → 这批请求没有产生草稿，ngram-mod 完全未生效")

    print()

    # 关键判断：prompt eval 占比
    pe = avg([r.get("prompt_eval_ms") for r in items])
    de = avg([r.get("decode_ms") for r in items])
    if pe and de:
        share = pe / (pe + de) * 100
        print("  prompt eval 占模型时间 %.0f%%，decode 占 %.0f%%" % (share, 100 - share))
        if share > 50:
            print("  → 主要瓶颈在输入处理，减少注入 token 比优化生成更有效")
        else:
            print("  → 主要瓶颈在生成，输入处理不是首要问题")
    print("=" * 58)


if __name__ == "__main__":
    report()
