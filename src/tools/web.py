# web.py - network tools for the agent: search and page fetch
#
# Design notes from measuring this machine first:
#
#   bing.com       200  1.1s   <- usable as the search backend
#   api.github.com 200  0.7s
#   duckduckgo     ConnectTimeout
#   wikipedia      ConnectTimeout
#   huggingface    ConnectTimeout
#   zhihu          403 (anti-bot)
#
# So: DuckDuckGo and Wikipedia are not reachable here and must not be the primary
# path. Bing's HTML endpoint works and returns parseable results. Site fetches
# fail often (timeouts, 403), so both tools return structured errors instead of
# raising -- an agent loop must be able to read "this failed, try another URL"
# rather than dying.
import re
import time
import urllib.parse

MAX_RESULTS = 5
FETCH_CHARS = 12000

UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def _client(timeout=15):
    import httpx
    return httpx.Client(headers=UA, timeout=timeout, follow_redirects=True,
                        verify=False)


# ------------------------------------------------------------------ extraction
_DROP = re.compile(r"<(script|style|noscript|svg|header|footer|nav|aside)"
                   r"[^>]*>.*?</\1>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\u00a0]+")
_BLANK = re.compile(r"\n\s*\n+")

_ENTITIES = {
    "&nbsp;": " ", "&amp;": "&", "&lt;": "<", "&gt;": ">",
    "&quot;": '"', "&#39;": "'", "&apos;": "'", "&mdash;": "—",
    "&ndash;": "–", "&hellip;": "…", "&middot;": "·",
}


def html_to_text(html):
    """Strip a page down to readable text.

    lxml is used when available: a regex pass cannot tell a navigation bar from
    an article, and on docs.python.org the naive version returned 182 characters
    of a 24000-character page. lxml walks the real tree, so `role=main` / `main` /
    `article` can be preferred and non-content nodes removed by tag rather than by
    guessing.

    Falls back to regex if lxml is missing -- the agent should still get something
    rather than an import error.
    """
    if not html:
        return ""

    try:
        from lxml import html as _lh
        tree = _lh.fromstring(html)
        for bad in tree.xpath(
                "//script|//style|//noscript|//nav|//header|//footer|//aside"):
            try:
                bad.getparent().remove(bad)
            except Exception:
                pass

        node = None
        for xp in ('//*[@role="main"]', "//main", "//article",
                   '//*[@id="content"]', '//*[contains(@class,"content")]',
                   "//body"):
            found = tree.xpath(xp)
            if found:
                node = found[0]
                break
        if node is None:
            node = tree

        text = node.text_content()
        text = re.sub(r"[ \t\u00a0]+", " ", text)
        text = re.sub(r"\r\n?", "\n", text)
        text = re.sub(r"\n\s*\n+", "\n\n", text)
        return text.strip()
    except Exception:
        pass

    # --- regex fallback (kept for environments without lxml)
    html = _DROP.sub(" ", html)
    html = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    html = re.sub(r"</(p|div|br|li|tr|h[1-6]|section|article)\s*>", "\n",
                  html, flags=re.I)
    html = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    text = _TAG.sub(" ", html)
    for k, v in _ENTITIES.items():
        text = text.replace(k, v)
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
    text = _WS.sub(" ", text)
    text = _BLANK.sub("\n\n", text)
    return text.strip()


def _title_of(html):
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if not m:
        return ""
    return html_to_text(m.group(1))[:160]


# ---------------------------------------------------------------------- search
_BING_H2 = re.compile(
    r'<h2[^>]*><a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a></h2>', re.S | re.I)
_BING_SNIPPET = re.compile(
    r'<p[^>]*class="[^"]*b_lineclamp[^"]*"[^>]*>(.*?)</p>', re.S | re.I)


def search(query, max_results=MAX_RESULTS, timeout=15):
    """Search via Bing's HTML endpoint.

    Returns (results, meta). Each result is {title, url, snippet}. Failures are
    reported in meta, never raised: the model needs to see what happened and try
    something else.
    """
    results = []
    meta = {"ok": False, "engine": "bing", "elapsed_ms": 0, "query": query}

    if not query or not query.strip():
        meta["error"] = "query 为空"
        return results, meta

    t0 = time.time()
    try:
        with _client(timeout) as c:
            r = c.get("https://www.bing.com/search", params={"q": query})
        meta["status"] = r.status_code
        if r.status_code != 200:
            meta["error"] = "HTTP %d" % r.status_code
            return results, meta

        snippets = [_TAG.sub(" ", s).strip()
                    for s in _BING_SNIPPET.findall(r.text)]
        seen = set()
        for i, (url, raw_title) in enumerate(_BING_H2.findall(r.text)):
            # Bing wraps some results in its own redirector; unwrap the target
            if "bing.com/ck/a" in url:
                m = re.search(r"[?&]u=a1([^&]+)", url)
                if m:
                    try:
                        url = urllib.parse.unquote(
                            __import__("base64").urlsafe_b64decode(
                                m.group(1) + "===")[2:].decode("utf-8", "replace"))
                    except Exception:
                        continue
            if url in seen:
                continue
            seen.add(url)
            title = _TAG.sub("", raw_title).strip()
            if not title:
                continue
            results.append({
                "title": title[:160],
                "url": url,
                "snippet": (snippets[i] if i < len(snippets) else "")[:300],
            })
            if len(results) >= max_results:
                break

        meta["ok"] = bool(results)
        meta["count"] = len(results)
        if not results:
            meta["error"] = "未解析到结果（页面结构可能变了）"
    except Exception as e:
        meta["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        meta["elapsed_ms"] = int((time.time() - t0) * 1000)
    return results, meta


# ----------------------------------------------------------------------- fetch
def fetch(url, max_chars=FETCH_CHARS, timeout=30):
    """Fetch a URL and return (text, meta).

    Handles the failure modes seen on this machine explicitly:
      * ConnectTimeout on blocked hosts (huggingface, wikipedia, duckduckgo)
      * 403 anti-bot pages (zhihu) -- reported with the status so the model knows
        the content is not really available rather than believing a stub page
    """
    text, meta = "", {"ok": False, "url": url, "elapsed_ms": 0}
    if not url or not url.strip():
        meta["error"] = "url 为空"
        return text, meta
    if not re.match(r"^https?://", url):
        url = "https://" + url
        meta["url"] = url

    t0 = time.time()
    try:
        with _client(timeout) as c:
            r = c.get(url)
        meta["status"] = r.status_code
        ctype = (r.headers.get("content-type") or "").lower()
        meta["content_type"] = ctype

        if r.status_code == 403:
            meta["error"] = "403 被拒绝访问（站点有反爬，内容不可得）"
            return text, meta
        if r.status_code >= 400:
            meta["error"] = "HTTP %d" % r.status_code
            return text, meta

        if "json" in ctype:
            text = r.text
        elif "html" in ctype or "xml" in ctype:
            text = html_to_text(r.text)
            meta["title"] = _title_of(r.text)
        else:
            text = r.text

        meta["raw_chars"] = len(text)
        if len(text) > max_chars:
            # the agent's window is small; a long page must be truncated, and the
            # model told so, or it will assume it read everything
            meta["truncated"] = True
            text = text[:max_chars] + "\n\n…（已截断，原文 %d 字符）" % meta["raw_chars"]

        meta["ok"] = bool(text.strip())
        if not meta["ok"]:
            meta["error"] = "页面无可读文本（可能需要 JS 渲染）"
    except Exception as e:
        meta["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        meta["elapsed_ms"] = int((time.time() - t0) * 1000)
    return text, meta


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("usage: web.py search <query> | web.py fetch <url>")
        raise SystemExit(0)

    cmd = sys.argv[1]
    arg = " ".join(sys.argv[2:])

    if cmd == "search":
        res, meta = search(arg)
        print("meta:", meta)
        for i, r in enumerate(res, 1):
            print("\n%d. %s" % (i, r["title"]))
            print("   %s" % r["url"])
            if r["snippet"]:
                print("   %s" % r["snippet"][:120])
    else:
        txt, meta = fetch(arg)
        print("meta:", meta)
        print("-" * 60)
        print(txt[:1500] if txt else "(空)")
