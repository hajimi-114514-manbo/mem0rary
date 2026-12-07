# chatview.py - Markdown-rendered transcript with copyable code blocks
#
# Replaces the QTextEdit transcript. Why: the old view could only show plain
# text with hand-built HTML spans, so code arrived unhighlighted and there was
# nowhere to hang a copy button -- QTextEdit understands too small an HTML
# subset. QWebEngineView gives real CSS and JavaScript, which is what makes a
# Typora-like reading surface possible.
#
# Streaming contract kept identical to the previous widget:
#     begin_stream() / append_stream(text) / end_stream()
#     add(role, text) / add_tool(...) / begin_thinking() / append_thinking() /
#     end_thinking() / clear()
#
# Streaming strategy: while a stream is open the page is NOT re-rendered per
# token. appending markdown incrementally produces broken output (an unfinished
# fence swallows the rest of the message), so the live text goes into a plain
# <pre> block for speed and is replaced by fully rendered Markdown once the
# answer completes. That is the same trade-off Typora makes on paste.
import json
import os
import sys

from PySide6.QtCore import QUrl, Qt, QTimer
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import QWebEngineSettings

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import markdown as mdr     # noqa: E402
import theme               # noqa: E402


def _palette():
    """Colours for the page, taken from the same palette the shell uses."""
    return {
        "bg": theme.t("canvas_bg"),
        "fg": theme.t("text"),
        "dim": theme.t("text_dim"),
        "mute": theme.t("text_mute"),
        "accent": theme.t("accent"),
        "row": theme.t("row_bg"),
        "border": theme.t("split_handle"),
    }


class ChatView(QWebEngineView):
    """Markdown transcript backed by a web view.

    Messages are accumulated as markdown strings and re-rendered as a whole
    document. Incremental DOM patching would be faster but the document is
    small and a full render keeps one code path for every message type.
    """

    ROLE_STYLE = {
        # role: (colour, label)
        "user": ("#7aa3f2", "你"),
        "agent": ("#c2cad6", "助手"),
        "tool": ("#8790a0", "工具"),
        "ok": ("#5cc99a", "完成"),
        "err": ("#d97878", "错误"),
        # white, not the muted grey: system lines carry load status and errors the
        # user needs to notice
        "sys": ("#ffffff", "系统"),
        "vision": ("#dcb56a", "视觉"),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []            # list of (role, markdown_text)
        # work that arrived before the page was ready, replayed on load
        self._pending_streams = []
        self._dom_count = 0        # how many _items are already in the DOM
        self._live = ""             # in-progress assistant text
        self._thinking = None       # in-progress reasoning text
        self._think_open = False

        # QWebEngineView paints an opaque page by default, which hides everything
        # under it -- the wallpaper backdrop included. Both the Qt widget and the
        # page's own background colour must be cleared.
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.page().setBackgroundColor(Qt.GlobalColor.transparent)

        s = self.settings()
        s.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)
        s.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
        s.setAttribute(
            QWebEngineSettings.WebAttribute.ScrollAnimatorEnabled, True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)

        self._ready = False
        self.loadFinished.connect(self._on_loaded)

        # Start the page during construction, NOT after the window is shown.
        #
        # QWebEngineView spins up its render process on first real render. If that
        # happens once the top-level window is already visible, Qt hides the
        # window and recreates its native handle -- measured as hideEvent at
        # 1047 ms followed by showEvent on a NEW hwnd at 1089 ms. Visually a
        # window flashes up, vanishes, and the real one appears.
        #
        # Measured over 3 runs each:
        #   no pre-warm at all          3/3 recreated
        #   render before show          0/3
        #   load(about:blank) first     0/3
        #
        # So the fix is the opposite of deferring: get the engine going early and
        # let it settle before the window is mapped.
        self._rerender()

    # ---------------------------------------------------------------- plumbing

    # ---------------------------------------------------------------- plumbing
    def _on_loaded(self, ok):
        self._ready = bool(ok)
        # the document just loaded, so whatever is in _items is now in the DOM
        self._dom_count = len(self._items)
        self._scroll_bottom()

        # Replay anything that arrived while the page was still loading. Without
        # this, tool output produced before loadFinished was lost for good -- the
        # text was in _items but never reached the DOM.
        if self._ready and self._pending_streams:
            pending, self._pending_streams = self._pending_streams, []
            for kind, card_id, text, chunk in pending:
                if kind == "tool":
                    self._stream_tool_text(card_id, text, chunk)

        if self._ready:
            self._start_clipboard_pump()

    def _scroll_bottom(self):
        if self._ready:
            self.page().runJavaScript(
                "window.scrollTo(0, document.body.scrollHeight);")

    def _body_html(self):
        """Compose every message into one HTML fragment."""
        parts = []
        for role, text in self._items:
            if role == "__raw__":
                # pre-built markup (tool cards) is injected as-is
                parts.append(text)
            else:
                parts.append(self._message_html(role, text))
        if self._thinking is not None:
            parts.append(self._thinking_html())
        if self._live:
            parts.append(self._message_html("agent", self._live, streaming=True))
        return "\n".join(parts)

    def _message_html(self, role, text, streaming=False):
        colour, label = self.ROLE_STYLE.get(role, ("#c2cad6", role))

        if role == "user":
            # user input is shown verbatim: it is not Markdown and must never be
            # interpreted, or a stray backtick would reformat the question
            body = ("<div class=\"ubody\">%s</div>"
                    % mdr._html.escape(text).replace("\n", "<br>"))
        elif streaming:
            # partial markdown renders badly (an open fence eats the rest), so
            # live output stays plain until the answer is complete
            body = ("<pre class=\"live\" id=\"livetext\">%s</pre>"
                    % mdr._html.escape(text))
        else:
            body = mdr.render(text)

        return (
            '<div class="msg">'
            '<div class="role" style="color:%s">%s</div>'
            '<div class="body">%s</div>'
            '</div>' % (colour, label, body))

    def _thinking_html(self):
        """Reasoning as a native <details> block: click to expand or collapse.

        Using <details>/<summary> instead of a JS click handler means the toggle
        keeps working after every full re-render -- a re-render rebuilds the DOM,
        so any event listener attached to the old nodes is gone. The browser
        handles the state, and `open` restores it on rebuild.

        The heading is a summary because that is what makes the whole row
        clickable, matching DSH's thinking control.
        """
        text = self._thinking or ""
        n = len(text)
        body = mdr._html.escape(text[-4000:]) if text else ""
        if self._think_open:
            summary = "思考中…（%d 字）" % n
        else:
            summary = "思考过程（%d 字）" % n
        open_attr = " open" if self._think_open else ""
        return (
            '<details class="think"%s>'
            '<summary class="thinkhead">%s</summary>'
            '<div class="thinkbody">%s</div>'
            '</details>' % (open_attr, summary, body))

    def _rebuild_page(self):
        """Full document write. Used only when the item list is replaced wholesale
        (initial load, session switch, clear+replay).

        Daily message updates go through _append_node instead: setHtml reloads the
        page, which destroys the DOM, the JS context and the copy-button handlers,
        and re-parses every historical message. Adding message 100 cost the same as
        re-rendering messages 1-100, so a long conversation got slower with every
        turn.
        """
        try:
            self._dom_count = len(self._items)
            self.setHtml(mdr.full_page(self._body_html(), _palette()),
                         QUrl("about:blank"))
        except Exception:
            pass

    def _start_clipboard_pump(self):
        """Poll the page for a pending copy request.

        The page cannot copy by itself: document.execCommand('copy') returns
        False under QtWebEngine (measured -- the button reported 已复制 while the
        clipboard stayed empty), and triggerAction(Copy) needs a real visible
        selection. So the page only records what the user asked for, and the
        clipboard is written here with QClipboard, which is unconditional.

        200 ms is chosen against human perception: a click that lands on the
        clipboard within a fifth of a second feels immediate, and the poll is a
        single runJavaScript call with no DOM work.
        """
        if getattr(self, "_clip_timer", None) is not None:
            return
        from PySide6.QtCore import QTimer

        self._clip_timer = QTimer(self)
        self._clip_timer.setInterval(200)
        self._clip_timer.timeout.connect(self._drain_clipboard)
        self._clip_timer.start()

    def _drain_clipboard(self):
        """Take window.__pending_copy if the page set one, and copy it."""
        def got(value):
            if not value:
                return
            try:
                from PySide6.QtWidgets import QApplication
                cb = QApplication.clipboard()
                if cb is not None:
                    cb.setText(value)
            except Exception:
                return
            # clear it so the next poll does not copy again and the label can
            # reset on the page
            self.page().runJavaScript(
                "(function(){window.__pending_copy=null;"
                "document.querySelectorAll('.copybtn.done').forEach(function(b){"
                "b.classList.remove('done');b.textContent='\u590d\u5236';});})()")

        try:
            self.page().runJavaScript(
                "(function(){var v=window.__pending_copy;"
                "window.__pending_copy=null;return v;})()", got)
        except Exception:
            pass

    def _append_js(self, html, animate=False):
        """JS that appends one message node.

        With animate=True the node starts 6 px low and transparent, then a
        transition on the next frame brings it into place. Small offset: the
        message is content the user just typed, so it should feel like it
        arrived, not like it flew in.

        A transition rather than an @keyframes animation. Keyframes replay every
        time the element is re-created, and _rebuild_page() re-creates every node
        -- switching sessions would make the whole transcript flash in sequence.
        Transitions only fire when a property actually changes, which is exactly
        once here.

        prefers-reduced-motion is honoured: the class is still applied but the
        media query in the stylesheet collapses the duration to 0.
        """
        if animate:
            style = ("opacity:0;transform:translateY(6px);"
                     "transition:opacity .18s ease-out,transform .18s ease-out;")
        else:
            style = ""

        # requestAnimationFrame twice: the first frame commits the initial style,
        # the second removes it. Removing it in the same frame as insertion gives
        # the browser nothing to animate from.
        return ("(function(){"
                "var m=document.getElementById('messages');if(!m){return;}"
                "var d=document.createElement('div');"
                "d.innerHTML=%s;"
                "var added=[];"
                "while(d.firstChild){var n=d.firstChild;m.appendChild(n);added.push(n);}"
                "%s"
                "window.scrollTo(0,document.body.scrollHeight);})()"
                % (json.dumps(html, ensure_ascii=False),
                   ('for(var i=0;i<added.length;i++){added[i].style.cssText="' + style + '";}'
                    "requestAnimationFrame(function(){"
                    "requestAnimationFrame(function(){"
                    "for(var i=0;i<added.length;i++){"
                    "added[i].style.opacity='1';"
                    "added[i].style.transform='none';}"
                    "});});") if animate else ""))

    def _rerender(self):
        """Render, coalescing bursts.

        Kept as the entry point so callers do not change. It now does an
        incremental append when the item list only grew since the last paint, and
        falls back to a full rebuild when the structure changed (clear, replay,
        session switch).
        """
        if getattr(self, "_render_pending", False):
            return
        self._render_pending = True

        def go():
            self._render_pending = False
            # NOTE: no _ready guard here. __init__ calls this before the page has
            # loaded, and that first call is what starts the load. Guarding on
            # _ready deadlocked startup: no load, so never ready, so never load.
            if not self._ready:
                self._rebuild_page()
                return
            prev = getattr(self, "_dom_count", 0)
            now = len(self._items)
            if now < prev:
                # structural change: the page must be rebuilt
                self._rebuild_page()
                return
            if now == prev:
                return
            # pure growth: append only the new items
            fresh = self._items[prev:]
            self._dom_count = now
            for role, text in fresh:
                if role == "__raw__":
                    html = text
                else:
                    html = self._message_html(role, text)

                animate = getattr(self, "_animate_next", False)
                self._animate_next = False
                self.page().runJavaScript(self._append_js(html, animate))

        from PySide6.QtCore import QTimer as _QTimer
        _QTimer.singleShot(0, go)

    # ------------------------------------------------------------- public API
    def add(self, role, text, animate=False):
        """Append one message.

        `animate` marks the message for a brief entrance transition. It is
        opt-in because only freshly typed user text benefits: replaying a session
        or appending tool cards should not make the transcript twitch.
        """
        if not text:
            return
        self._items.append((role, text))
        if animate:
            self._animate_next = True
        self._rerender()

    def add_tool(self, name, args_json, result):
        """Render a tool card, streaming its output in.

        The tool has already finished -- this is a *display* stream, not an
        execution stream. It matters because a full render of a 3000-char result
        (escape + layout + WebEngine reparse) visibly lags, and on a long
        transcript the card appeared only after a pause. Feeding the text in
        chunks makes the card show instantly and fill while the UI stays
        responsive.
        """
        args = (args_json or "").strip()
        head = "%s%s" % (name, (" " + args) if args else "")
        self._tool_seq = getattr(self, "_tool_seq", 0) + 1
        card_id = "tool-%d" % self._tool_seq
        text = result or ""

        # <details> rather than a JS toggle: every structural change rebuilds the
        # DOM, which discards listeners. The browser keeps its own open/closed
        # state per element, so the card stays usable after a re-render.
        #
        # Closed by default: a tool result can be thousands of characters and
        # would otherwise bury the conversation it belongs to.
        # The details element carries `open` permanently and .open drives the
        # animation instead. A closed <details> drops its content from the render
        # tree instantly, so nothing is left to animate on collapse -- the body
        # would disappear rather than shrink.
        html = (
            '<details class="toolcard" id="%s" open>'
            '<summary class="toolhead">%s</summary>'
            '<div class="toolwrap"><div class="toolinner">'
            '<pre class="toolout"></pre>'
            '</div></div>'
            '</details>' % (card_id, mdr._html.escape(head)))
        self._items.append(("__raw__", html))
        self._rerender()
        self._stream_tool_text(card_id, text)

    def _stream_tool_text(self, card_id, text, chunk=600):
        """Feed text into an already-rendered card, one chunk per frame."""
        if not text:
            return
        pieces = [text[i:i + chunk] for i in range(0, len(text), chunk)]
        state = {"i": 0, "acc": ""}

        def step():
            if state["i"] >= len(pieces):
                return
            if not self._ready:
                # The page is not loaded yet. Returning here used to drop the
                # rest of the text permanently: the card was already in _items,
                # the chunker had started, and nothing rescheduled it, so a tool
                # result produced before loadFinished never reached the screen.
                #
                # Park the work and replay it once the page is ready instead.
                self._pending_streams.append(("tool", card_id, text, chunk))
                return
            piece_now = pieces[state["i"]]
            state["i"] += 1
            # append rather than resend: a 30 KB result split into 50 chunks used
            # to transfer the first 30 KB fifty times over
            js = ("(function(){var c=document.getElementById(%s);"
                  "if(!c){return;}var p=c.querySelector('pre');"
                  "p.appendChild(document.createTextNode(%s));"
                  "window.scrollTo(0,document.body.scrollHeight);})()"
                  % (json.dumps(card_id),
                     json.dumps(piece_now, ensure_ascii=False)))
            self.page().runJavaScript(js)
            if state["i"] < len(pieces):
                # 8 ms is ~half a 60 Hz frame: fast enough that a 3000-char
                # result fills within one perceived moment, slow enough to keep
                # the render queue from backing up
                QTimer.singleShot(8, step)

        QTimer.singleShot(0, step)

    def clear(self):
        self._items = []
        self._live = ""
        self._thinking = None
        self._think_open = False
        self._pending_streams = []
        self._dom_count = 0
        self._gen = getattr(self, "_gen", 0) + 1   # invalidate queued flushes
        self._pending_piece = ""
        self._flush_pending = False
        # empty the container in place; a full rebuild would reload the page and
        # lose the JS context for no reason
        if self._ready:
            self.page().runJavaScript(
                "(function(){var m=document.getElementById('messages');"
                "if(m){m.innerHTML='';}})()")
        else:
            self._rerender()

    # --- streaming
    def begin_stream(self):
        """Open the live block.

        A placeholder element must exist in the CURRENT document before deltas
        arrive, but _rerender() is asynchronous (it defers to the next event-loop
        turn to avoid blocking). So the first deltas landed while the page still
        had no pre.live and the JS returned early -- the stream looked dead.

        Fix: write the live block into the DOM immediately via JS, not by waiting
        for a full render.
        """
        self._live = ""
        # Bump the generation so any callback queued for a previous stream
        # becomes inert. end_stream() clears _live immediately while a
        # QTimer.singleShot(flush) is still queued; without this check that stale
        # flush runs against the next stream's DOM.
        self._gen = getattr(self, "_gen", 0) + 1
        self._pending_piece = ""
        self._flush_pending = False
        if self._ready:
            js = (
                "(function(){"
                "var old=document.getElementById('livewrap');"
                "if(old){old.remove();}"
                "var d=document.createElement('div');"
                "d.className='msg';d.id='livewrap';"
                "d.innerHTML='<div class=\"role\" style=\"color:#c2cad6\">助手</div>'"
                "+'<pre class=\"live\" id=\"livetext\"></pre>';"
                # Append INSIDE #messages, not to <body>. #messages is a child of
                # body, so a live block appended to body lands AFTER the whole
                # conversation -- and stays there while later messages are
                # appended inside #messages, putting the answer below the next
                # question.
                "var m=document.getElementById('messages');"
                "(m||document.body).appendChild(d);"
                "window.scrollTo(0,document.body.scrollHeight);"
                "})()")
            self.page().runJavaScript(js)
        self._live_open = True

    def append_stream(self, piece):
        """Append one delta. Buffered, then flushed once per frame."""
        self._live += piece
        if not self._ready:
            return

        # Buffer FIRST, unconditionally. The previous version returned early when
        # a flush was already queued -- and deltas arrive much faster than the
        # 30 ms timer, so nearly every delta took that path and never entered the
        # buffer. _live stayed correct (end_stream re-renders from it), but the
        # live view silently lost those characters and they blinked back in when
        # the stream ended.
        self._pending_piece = getattr(self, "_pending_piece", "") + piece

        # coalesce: one JS round-trip per frame instead of per token
        if getattr(self, "_flush_pending", False):
            return
        self._flush_pending = True

        gen = self._gen

        def flush():
            if gen != self._gen:
                return          # a newer stream owns the page now
            self._flush_pending = False
            chunk = getattr(self, "_pending_piece", "")
            self._pending_piece = ""
            if not chunk:
                return
            # Append only the new text. Sending the whole of _live on every
            # flush cost O(n) per frame: at 10 000 characters that is the entire
            # answer re-serialised and re-sent every 30 ms, so the cost grew with
            # the answer instead of staying flat.
            js = (
                "(function(){"
                "var e=document.getElementById('livetext');"
                "if(!e){return;}"
                "e.appendChild(document.createTextNode(%s));"
                "window.scrollTo(0,document.body.scrollHeight);"
                "})()" % json.dumps(chunk, ensure_ascii=False))
            self.page().runJavaScript(js)

        QTimer.singleShot(30, flush)

    def end_stream(self):
        """Fold the streamed text into a rendered message.

        The re-render is deferred by one event-loop turn. Rendering a long
        answer rebuilds the whole document synchronously, and doing that from
        inside a signal handler blocked the UI update that follows it -- the
        window stayed on "waiting for model" long after the answer had arrived.
        """
        text = self._live
        self._live = ""
        # invalidate queued flushes so they cannot append into the rendered block
        self._gen = getattr(self, "_gen", 0) + 1
        self._pending_piece = ""
        self._flush_pending = False
        if self._ready:
            # drop the transient DOM node; the full re-render below replaces it
            # with the markdown-rendered version
            self.page().runJavaScript(
                "(function(){var e=document.getElementById('livewrap');"
                "if(e){e.remove();}})()")
        if text.strip():
            self._items.append(("agent", text))
        from PySide6.QtCore import QTimer as _QTimer
        _QTimer.singleShot(0, self._rerender)

    # --- thinking
    def begin_thinking(self):
        self._thinking = ""
        self._think_open = True
        self._rerender()

    def append_thinking(self, piece):
        """Buffer reasoning text and flush on a timer.

        This used to fire one runJavaScript per fragment, each carrying a
        JSON-serialised slice of the last 1500 characters. Reasoning arrives in
        dozens of pieces per second, so that produced exactly the bridge backlog
        the answer path was already batched to avoid -- and re-sent the whole
        visible window every time.

        Flushing appends only the new text, same as the answer stream.
        """
        if not piece:
            return
        if self._thinking is None:
            self.begin_thinking()
        self._thinking += piece
        self._thinking_buf = getattr(self, "_thinking_buf", "") + piece

        if getattr(self, "_think_pending", False):
            return
        self._think_pending = True

        def flush():
            self._think_pending = False
            buf = getattr(self, "_thinking_buf", "")
            self._thinking_buf = ""
            if not buf or not self._ready:
                return
            js = ("(function(){var e=document.querySelector('.thinkbody');"
                  "if(!e){return;}"
                  "e.appendChild(document.createTextNode(%s));"
                  "window.scrollTo(0,document.body.scrollHeight);})()"
                  % json.dumps(buf, ensure_ascii=False))
            self.page().runJavaScript(js)

        QTimer.singleShot(60, flush)


    def end_thinking(self):
        self._think_open = False
        self._rerender()
