# markdown.py - Markdown -> styled HTML for the transcript view
#
# Route chosen: QWebEngineView rather than QTextEdit.
#   QTextEdit understands only a small HTML subset -- no <pre> styling worth
#   using, no <button>, no JS. A copy button per code block is impossible there.
#   The cost is one Chromium process (~150 MB), which is acceptable next to a
#   5.6 GB model.
#
# Rendering style follows Typora/DSH: generous spacing, quiet chrome, code
# blocks as cards with a language label and a copy affordance.
import html as _html
import re

try:
    from markdown_it import MarkdownIt
    _HAVE_MD = True
except Exception:
    _MD = None
    _HAVE_MD = False

try:
    from pygments import highlight as _pyg_highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import get_lexer_by_name, guess_lexer
    _HAVE_PYG = True
except Exception:
    _HAVE_PYG = False


def _md():
    """Configured parser: tables, strikethrough, fenced code, autolinks."""
    global _MD
    if not _HAVE_MD:
        return None
    try:
        return _MD
    except NameError:
        pass
    # linkify needs the optional linkify-it-py package; markdown links written
    # as [text](url) still work without it, so it is not worth a dependency
    _MD = (MarkdownIt("commonmark", {"html": False, "linkify": False,
                                     "typographer": True})
           .enable("table")
           .enable("strikethrough"))
    return _MD


# --------------------------------------------------------------- highlighting
def highlight_code(code, lang):
    """Return HTML for one code block, with a Pygments fallback.

    Unknown languages fall back to escaped plain text rather than raising --
    a half-written snippet during streaming often has no usable language tag.
    """
    if _HAVE_PYG:
        try:
            if lang:
                try:
                    lexer = get_lexer_by_name(lang, stripnl=False)
                except Exception:
                    lexer = guess_lexer(code)
            else:
                lexer = guess_lexer(code)
            fmt = HtmlFormatter(nowrap=True)
            body = _pyg_highlight(code, lexer, fmt)
            return body
        except Exception:
            pass
    return _html.escape(code)


def _code_block(code, lang):
    """One fenced block: header row with language + copy button, then code."""
    lang_label = (lang or "").strip() or "text"
    safe_lang = _html.escape(lang_label, quote=True)
    # the raw text goes into a data attribute so the button can copy the
    # original without reading it back out of the highlighted DOM
    payload = _html.escape(code, quote=True)
    body = highlight_code(code, lang)

    return (
        '<div class="codeblock">'
        '<div class="codehead">'
        '<span class="codelang">%s</span>'
        '<button class="copybtn" data-code="%s">复制</button>'
        '</div>'
        '<pre><code>%s</code></pre>'
        '</div>' % (safe_lang, payload, body)
    )


# ------------------------------------------------------------------ rendering
_FENCE = re.compile(r"^```([^\n`]*)\n(.*?)^```\s*$", re.S | re.M)


def _replace_fences(text):
    """Swap fenced blocks for placeholders, returning (text, blocks).

    markdown-it would emit <pre><code>, but we need our own card markup with a
    button, so the fences are lifted out first and reinjected afterwards. A
    placeholder is used rather than raw HTML because html:False is deliberate --
    model output must not be able to inject tags.
    """
    blocks = []

    def grab(m):
        lang = (m.group(1) or "").strip()
        code = m.group(2)
        # a trailing newline is part of the fence, not the content
        if code.endswith("\n"):
            code = code[:-1]
        blocks.append(_code_block(code, lang))
        return "\n@@CODEBLOCK_%d@@\n" % (len(blocks) - 1)

    return _FENCE.sub(grab, text), blocks


def render(text):
    """Markdown text -> full HTML fragment for injection into the page."""
    if not text:
        return ""
    md = _md()
    if md is None:
        return "<pre>%s</pre>" % _html.escape(text)

    stripped, blocks = _replace_fences(text)
    body = md.render(stripped)

    for i, b in enumerate(blocks):
        body = body.replace("<p>@@CODEBLOCK_%d@@</p>" % i, b)
        body = body.replace("@@CODEBLOCK_%d@@" % i, b)
    return body


def full_page(body_html, css_vars=None):
    """Wrap a fragment in the document shell, with styles and copy-button JS."""
    v = css_vars or {}
    bg = v.get("bg", "#161920")
    fg = v.get("fg", "#c2cad6")
    dim = v.get("dim", "#8790a0")
    mute = v.get("mute", "#6a7385")
    accent = v.get("accent", "#5b8def")
    row = v.get("row", "#252a36")
    border = v.get("border", "#2b3040")

    return """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
* { box-sizing: border-box; }
body {
    margin: 0; padding: 16px 20px 32px;
    /* transparent so the window's backdrop shows through the transcript;
       panels above this page carry their own tint */
    background: transparent; color: %(fg)s;
    font-family: "Microsoft YaHei UI", "Segoe UI Variable Text", "Segoe UI", sans-serif;
    font-size: 13.5px; line-height: 1.75;
    word-wrap: break-word; overflow-wrap: anywhere;
}
h1, h2, h3, h4 { color: #eef2f8; font-weight: 600; line-height: 1.4; }
h1 { font-size: 20px; margin: 22px 0 12px; }
h2 { font-size: 17px; margin: 20px 0 10px; }
h3 { font-size: 15px; margin: 16px 0 8px; }
h4 { font-size: 14px; margin: 14px 0 6px; }
p { margin: 9px 0; }
ul, ol { margin: 9px 0; padding-left: 24px; }
li { margin: 4px 0; }
a { color: %(accent)s; text-decoration: none; }
a:hover { text-decoration: underline; }
strong { color: #eef2f8; font-weight: 600; }
em { color: %(fg)s; }
hr { border: none; border-top: 1px solid %(border)s; margin: 18px 0; }
blockquote {
    margin: 10px 0; padding: 2px 12px;
    border-left: 2px solid %(border)s; color: %(dim)s;
}
code {
    font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
    font-size: 12.5px;
    background: %(row)s; color: #e6c07b;
    padding: 1.5px 5px; border-radius: 4px;
}
table { border-collapse: collapse; margin: 12px 0; font-size: 13px; }
th, td { border: 1px solid %(border)s; padding: 6px 11px; text-align: left; }
th { background: %(row)s; color: #eef2f8; font-weight: 600; }
tr:nth-child(even) td { background: rgba(255,255,255,0.015); }

/* message shell */
.msg { margin: 0 0 18px; }
.role {
    font-size: 11.5px; font-weight: 600; letter-spacing: .3px;
    margin-bottom: 5px; opacity: .85;
}
.body > *:first-child { margin-top: 0; }
.body > *:last-child { margin-bottom: 0; }
.ubody { white-space: pre-wrap; }

/* live (streaming) output: plain, never parsed while incomplete */
pre.live {
    margin: 0; padding: 0; background: none; border: none;
    font-family: inherit; font-size: inherit; line-height: inherit;
    color: inherit; white-space: pre-wrap; word-wrap: break-word;
}

/* tool call card */
.toolcard {
    margin: 10px 0; border-radius: 9px; overflow: hidden;
    background: #0f1116; border-left: 2px solid %(accent)s;
}
.toolhead {
    padding: 5px 11px; background: %(row)s;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 11.5px; color: %(accent)s;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    /* <summary> ships a disclosure triangle and a focus ring; keep the first
       (it signals the card opens) and drop the second */
    cursor: pointer; list-style: none; outline: none;
}
.toolhead::-webkit-details-marker { color: %(accent)s; }
/* Expand/collapse animation.
   The body is wrapped in a grid container and the row track goes 0fr -> 1fr.
   That animates to the content's natural height without knowing it -- tool
   output can be ten lines or ten thousand characters, and max-height would
   need a guessed ceiling (too small clips, too large distorts the timing).

   <details> is kept permanently open, with .open on the element driving the
   track. Reason: a closed <details> removes its content from the render tree
   immediately, so a collapse transition has no starting point and the body
   would vanish instead of shrinking. The JS at the bottom of the page
   intercepts the summary click to prevent the native toggle. */
.toolwrap {
    display: grid; grid-template-rows: 0fr;
    transition: grid-template-rows .24s ease-out;
}
details.toolcard.open > .toolwrap { grid-template-rows: 1fr; }
.toolwrap > .toolinner { overflow: hidden; min-height: 0; }
/* no transition while the user has asked for reduced motion */
@media (prefers-reduced-motion: reduce) {
    .toolwrap { transition: none; }
}
.toolout {
    margin: 0; padding: 9px 12px; overflow-x: auto;
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 12px; line-height: 1.55; color: %(dim)s;
    white-space: pre-wrap; word-wrap: break-word;
}

/* thinking block: <details> so the toggle survives re-renders */
.think {
    margin: 0 0 14px; padding: 0;
    background: %(row)s; border-left: 2px solid %(border)s;
    border-radius: 6px;
}
.think > summary {
    list-style: none;          /* hide the default triangle */
    cursor: pointer;
    padding: 6px 11px;
    font-size: 11.5px; color: %(mute)s;
    user-select: none;
    display: flex; align-items: center; gap: 6px;
}
.think > summary::-webkit-details-marker { display: none; }
.think > summary::before {
    content: "▸";
    font-size: 10px;
    transition: transform .12s ease;
}
.think[open] > summary::before { content: "▾"; }
.think > summary:hover { color: %(dim)s; }
.thinkbody {
    padding: 0 11px 8px 11px;
    font-size: 12px; color: %(mute)s;
    white-space: pre-wrap; line-height: 1.6;
    max-height: 260px; overflow-y: auto;
}

.codeblock {
    margin: 12px 0; border-radius: 9px; overflow: hidden;
    background: #0f1116; border: 1px solid %(border)s;
}
.codehead {
    display: flex; align-items: center; justify-content: space-between;
    padding: 5px 11px; background: %(row)s;
    font-size: 11.5px; color: %(mute)s;
}
.codelang { text-transform: lowercase; letter-spacing: .3px; }
.copybtn {
    background: transparent; border: 1px solid %(border)s;
    color: %(dim)s; border-radius: 5px; padding: 2px 9px;
    font-size: 11.5px; cursor: pointer;
    font-family: inherit;
}
.copybtn:hover { background: rgba(255,255,255,0.06); color: #eef2f8; }
.copybtn.done { color: #5cc99a; border-color: #5cc99a; }
.codeblock pre {
    margin: 0; padding: 12px 14px; overflow-x: auto;
    font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
    font-size: 12.5px; line-height: 1.6; color: #d6deeb;
}
.codeblock pre code { background: none; padding: 0; color: inherit; }

/* Pygments tokens, low-saturation to match the shell */
.highlight .k, .k { color: #c792ea; }
.highlight .s, .s, .s1, .s2 { color: #c3e88d; }
.highlight .c, .c, .c1 { color: %(mute)s; font-style: italic; }
.highlight .nb, .nb { color: #82aaff; }
.highlight .nf, .nf { color: #82aaff; }
.highlight .mi, .mi, .mf { color: #f78c6c; }
.highlight .o, .o { color: #89ddff; }
::-webkit-scrollbar { width: 11px; height: 11px; }
::-webkit-scrollbar-thumb { background: %(row)s; border-radius: 6px; }
::-webkit-scrollbar-thumb:hover { background: %(mute)s; }
::-webkit-scrollbar-track { background: transparent; }
</style></head>
<body><div id="messages">%(body)s</div>
<script>
// Copy buttons hand the text to Python instead of copying here.
//
// Two independent failures made the old approach useless:
//
//   1. document.execCommand('copy') always returns False under QtWebEngine
//      (measured). The button said 已复制 while the clipboard stayed empty --
//      feedback without effect, the worst kind.
//
//   2. The listener was attached once with querySelectorAll('.copybtn'), so it
//      never saw buttons added later. Every streamed answer was uncopyable.
//
// So: delegated listener, and it only records the text. Python polls
// window.__pending_copy, writes the real clipboard with QClipboard, and calls
// back to reset the label. Delegation also survives _rebuild_page(), which
// replaces every node.
window.__pending_copy = null;

document.addEventListener('click', function (e) {
    var b = e.target;
    while (b && b !== document && !(b.classList && b.classList.contains('copybtn'))) {
        b = b.parentElement;
    }
    if (!b || b === document) return;
    window.__pending_copy = b.getAttribute('data-code') || '';
    b.classList.add('done');
    b.textContent = '已复制';
});

// Tool card open/close with animation.
//
// Delegated from document, not bound per card: _rebuild_page() replaces every
// node, so per-element listeners would be lost and the cards would fall back to
// the native <details> toggle (instant, no animation).
//
// preventDefault stops the browser from flipping [open]; the .open class drives
// the grid track instead. See .toolwrap in the stylesheet for why.
document.addEventListener('click', function (e) {
    var s = e.target;
    while (s && s !== document && !(s.tagName === 'SUMMARY'
            && s.parentElement && s.parentElement.classList.contains('toolcard'))) {
        s = s.parentElement;
    }
    if (!s || s === document) return;
    e.preventDefault();
    var card = s.parentElement;
    card.classList.toggle('open');
});
</script>
</body></html>""" % {
        "bg": bg, "fg": fg, "dim": dim, "mute": mute,
        "accent": accent, "row": row, "border": border,
        "body": body_html,
    }


if __name__ == "__main__":
    sample = """## 示例

这是**粗体**、`行内代码` 和[链接](https://example.com)。

```python
def add(a, b):
    # 相加
    return a + b
```

| 列A | 列B |
|---|---|
| 1 | 2 |

> 引用一行
"""
    frag = render(sample)
    print(frag[:400])
    print("...")
    print("代码块数:", frag.count("codeblock"))
    print("复制按钮数:", frag.count("copybtn"))
