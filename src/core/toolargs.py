"""Tool-argument repair, shared by the GUI worker and the control API.

Both entry points had their own copy of the agent loop, and the repair logic
only ever lived in one of them. That is how a fix could work in the GUI and still
be missing on the API path -- the two implementations drifted.

The repairs live here so there is one implementation to keep correct.

Three shapes, in the order they are attempted:

  1. _py_literal_to_json   '[{'a': 'b'}]'  ->  '[{"a": "b"}]'
     Deterministic. A grammar difference, not corruption.

  2. _escape_control_chars  a raw newline inside a string value
     Deterministic. JSON allows newlines between tokens but not inside strings.

  3. _escape_inner_quotes   a bare double quote inside a string value
     A heuristic. A quote ends a value only when the next non-space character is
     one of , } ] : -- the only positions where that is legal. When several
     quotes are in play the choice is genuinely ambiguous, and guessing wrong
     changes the meaning of a command.

Every pass is accepted only if json.loads confirms the result, and the caller
falls back to the original text if nothing works. A repair must never make a
payload worse.
"""
import json
import re


def _py_literal_to_json(text):
    """Rewrite a Python-style literal into JSON.

    Single-quoted strings become double-quoted, quotes inside them are escaped,
    and True/False/None become true/false/null. Text that already uses double
    quotes is returned unchanged.

    Returns (text, changed).
    """
    out = []
    i = 0
    n = len(text)
    changed = False
    in_str = False
    quote = None

    while i < n:
        ch = text[i]

        if in_str:
            if ch == "\\" and i + 1 < n:
                nxt = text[i + 1]
                if quote == "'" and nxt == "'":
                    # Python \' is a literal apostrophe; JSON needs no escape
                    out.append("'")
                    changed = True
                    i += 2
                    continue
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            if ch == quote:
                in_str = False
                out.append('"')
                i += 1
                continue
            if ch == '"':
                out.append('\\"')
                changed = True
                i += 1
                continue
            out.append(ch)
            i += 1
            continue

        if ch in ("'", '"'):
            in_str = True
            quote = ch
            if ch == "'":
                changed = True
            out.append('"')
            i += 1
            continue

        out.append(ch)
        i += 1

    if not changed:
        return text, False

    result = "".join(out)
    for py, js in (("True", "true"), ("False", "false"), ("None", "null")):
        result = re.sub(r"\b%s\b" % py, js, result)
    return result, True


def _escape_control_chars(text):
    """Escape raw newlines/tabs that appear inside a JSON string value.

    Returns (text, changed).
    """
    out = []
    i = 0
    n = len(text)
    in_str = False
    esc = False
    changed = False

    while i < n:
        ch = text[i]
        if esc:
            out.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
            i += 1
            continue
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            i += 1
            continue
        if in_str:
            if ch == "\n":
                out.append("\\n")
                changed = True
                i += 1
                continue
            if ch == "\r":
                # drop it: \r\n would otherwise become \n\n
                i += 1
                changed = True
                continue
            if ch == "\t":
                out.append("\\t")
                changed = True
                i += 1
                continue
        out.append(ch)
        i += 1

    return "".join(out), changed


def _escape_inner_quotes(text):
    """Escape bare double quotes that sit inside a JSON string value.

    The heuristic: a quote closes the value only when the next non-space
    character is one of , } ] : -- the only positions where a closing quote can
    legally appear. Anything else is treated as content.

    Returns the rewritten text.
    """
    out = []
    in_str = False
    esc = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if esc:
            out.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
            i += 1
            continue
        if ch == '"':
            if not in_str:
                in_str = True
                out.append(ch)
                i += 1
                continue
            rest = text[i + 1:].lstrip()
            if rest[:1] in (",", "}", "]", ":") or rest == "":
                in_str = False
                out.append(ch)
            else:
                out.append('\\"')
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# Order matters: quotes are converted first so the control-char pass can track
# string boundaries through double quotes only. Running the control-char pass
# first made it mis-pair on single quotes and escape structural newlines too.
_PASSES = (_py_literal_to_json, _escape_control_chars, _escape_inner_quotes)


def repair_arguments(raw):
    """Return (text, ok) for a tool call's arguments blob.

    ok is True when the returned text parses as JSON. On failure the original
    text is returned with ok=False, so the caller can refuse the call rather
    than send something that the server will reject.
    """
    if not raw:
        return "{}", True

    try:
        json.loads(raw)
        return raw, True
    except Exception:
        pass

    fixed = raw
    for _pass in _PASSES:
        try:
            json.loads(fixed)
            break                       # nothing left to fix
        except Exception:
            pass
        try:
            if _pass is _escape_inner_quotes:
                candidate = _pass(fixed)
                did = candidate != fixed
            else:
                candidate, did = _pass(fixed)
        except Exception:
            continue
        if did and candidate != fixed:
            fixed = candidate

    try:
        json.loads(fixed)
        return fixed, True
    except Exception:
        return raw, False


if __name__ == "__main__":
    import sys

    CASES = [
        ('{"cmd": "echo hi"}', True),
        ("[{'role': 'user', 'content': 'x'}]", True),
        ('{"content": "line1\nline2"}', True),
        ('{"cmd": "print("hello")"}', True),
        ('{"cmd": "print("=")"}', True),
        ('{"cmd": "if x == "a": print("b")"}', False),
    ]
    bad = 0
    for raw, expect in CASES:
        fixed, ok = repair_arguments(raw)
        mark = "OK " if ok == expect else "MISMATCH"
        if ok != expect:
            bad += 1
        print("%-8s ok=%-5s %s" % (mark, ok, fixed[:70]))
    sys.exit(1 if bad else 0)
