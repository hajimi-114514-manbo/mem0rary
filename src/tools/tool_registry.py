# tool_registry.py - the tool set exposed to the model
#
# Four tools, deliberately few. Every tool schema costs tokens on every request,
# so on a 4K window the count is the budget: four compact schemas fit where
# Codex's ten did not.
#
# Memory writes are NOT tools here. The harness performs them from what the model
# already said, so the model never spends attention on bookkeeping.
import json
import os
import re
import subprocess
import sys

import pruner
import everything as es
import reader as reader_mod
import narrative as nv

SHELL_TIMEOUT = int(os.environ.get("BONSAI_SHELL_TIMEOUT", "180"))

# Every child console program must be spawned without a window. pythonw has no
# console of its own, so each powershell.exe call was allocating a fresh one --
# the black window that flashed on every run_cmd.
_NO_WINDOW = 0x08000000          # CREATE_NO_WINDOW
_STARTUPINFO = None
try:
    _STARTUPINFO = subprocess.STARTUPINFO()
    _STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _STARTUPINFO.wShowWindow = 0  # SW_HIDE
except Exception:
    pass


def _spawn_kwargs():
    """Kwargs that keep a console from appearing for a child process."""
    kw = {"creationflags": _NO_WINDOW}
    if _STARTUPINFO is not None:
        kw["startupinfo"] = _STARTUPINFO
    return kw
# Was 4000, which truncated ordinary source files mid-function and forced the
# model into repeated reads. 20000 covers virtually every hand-written file.
READ_LIMIT = int(os.environ.get("BONSAI_READ_LIMIT", "20000"))

# ------------------------------------------------------------------- schemas
_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "run_cmd",
            "description": "执行 PowerShell 命令，返回 stdout/stderr",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string", "description": "要执行的命令"},
                },
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_script",
            "description": ("执行已有脚本文件（.ps1/.py/.bat）。"
                            "命令里要写引号或换行时，先 write_file 再用它"),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "脚本路径"},
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，传给脚本的参数",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": ("精确替换文件里的一段原文。改已有文件优先用它，"
                            "不必重写整个文件"),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "old_string": {
                        "type": "string",
                        "description": ("要被替换的原文，按子串匹配（不必写缩进，"
                                        "原有缩进会保留）。默认要求只出现一次"),
                    },
                    "new_string": {
                        "type": "string",
                        "description": "新内容。删除这段就给空字符串",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "old_string 出现多次时，是否全部替换",
                    },
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    es.SCHEMA,
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文本文件",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": ("写入文件（覆盖或新建）。长内容用 lines 数组："
                            "一行一个元素，不必在字符串里写换行"),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {
                        "type": "string",
                        "description": "完整内容。短内容用这个",
                    },
                    "lines": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": ("按行的内容，一行一个元素。"
                                        "写代码优先用这个，换行由数组表达，"
                                        "不必转义 \\n"),
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_long_text",
            "description": "读取长文/小说的下一块并提炼（自动分批，每次 1500 字）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文本文件路径"},
                    "reset": {"type": "boolean",
                              "description": "从头开始读，忽略上次进度"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_narrative",
            "description": "更新阅读状态：场景卡/人物卡/关系/伏笔。读完一块后调用",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["state", "entity", "relation",
                                 "plant", "resolve"],
                        "description": "state=场景卡 entity=人物卡 relation=关系变化 "
                                       "plant=新埋伏笔 resolve=回收伏笔",
                    },
                    "scene": {"type": "string", "description": "state: 当前场景"},
                    "cast": {"type": "string", "description": "state: 在场人物"},
                    "conflict": {"type": "string", "description": "state: 当前冲突"},
                    "last": {"type": "string", "description": "state: 刚发生的事"},
                    "name": {"type": "string", "description": "entity/relation: 人物名"},
                    "traits": {"type": "string", "description": "entity: 性格，逗号分隔"},
                    "knowledge": {"type": "string", "description": "entity: 角色已知，逗号分隔"},
                    "unknown": {"type": "string",
                                "description": "entity: 读者知道但角色不知道，逗号分隔"},
                    "with_who": {"type": "string", "description": "relation: 对方人物名"},
                    "rtype": {"type": "string", "description": "relation: 关系类型"},
                    "status": {"type": "string", "description": "relation: 关系状态"},
                    "since": {"type": "string", "description": "relation: 从哪一章/块开始"},
                    "desc": {"type": "string", "description": "plant: 伏笔内容"},
                    "planted": {"type": "string", "description": "plant: 埋设位置"},
                    "fid": {"type": "string", "description": "resolve: 伏笔编号如 F-001"},
                    "resolved_at": {"type": "string", "description": "resolve: 回收位置"},
                    "payoff": {"type": "string", "description": "resolve: 如何回收"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索，返回标题/链接/摘要（需要最新信息时用）",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "max_results": {"type": "integer",
                                    "description": "返回条数，默认 5，最多 10"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "抓取网页正文并转成纯文本（配合 web_search 使用）",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "完整 URL（含 http）"},
                    "max_chars": {"type": "integer",
                                  "description": "最多返回字符数，默认 12000"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "向用户提问并等待回答。信息不足、需求含糊、或需要用户做选择时用",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "要问的问题"},
                    "options": {
                        "type": "string",
                        "description": "可选：预设选项，逗号分隔。给了选项用户可直接点选",
                    },
                    "allow_free_text": {
                        "type": "boolean",
                        "description": "是否允许自由输入，默认 true",
                    },
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "final_answer",
            "description": "任务完成，提交最终结论",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "结论"},
                },
                "required": ["text"],
            },
        },
    },
]


# ---------------------------------------------------------------- tiers
#
# Tool definitions cost tokens on EVERY request, and the bill has grown: 11 tools
# is now 1548 tokens, 19% of the 8192 window. Most of that is detail the current
# task cannot use -- update_narrative alone is 456 tokens of narrative-card
# parameters, useless in a code task.
#
# So the high-frequency tools stay resident and the rest are folded into named
# groups the model can expand on demand. Measured:
#
#   as-is                1548
#   resident + catalog    779   (code task, saves 769)
#   + web                 975   (needs network, saves 573)
#   + read               1337   (novel/long-read, saves 211)
#   everything expanded  1677   (WORSE than flat 1548)
#
# The last line is why folding must be lazy: pre-expanding defeats the purpose.
#
# Resident tools are chosen by expected frequency, not size. A task almost always
# reads, writes and runs something, so keeping those inline avoids a list_tools
# round trip -- and a round trip is 9-20 s on this card, far more expensive than
# the ~400 tokens it saves.
RESIDENT = ("read_file", "write_file", "edit_file", "find_files",
            "run_cmd", "run_script", "final_answer")

FOLDED = {
    "web": {
        "desc": "联网搜索与抓取网页正文",
        "tools": ("web_search", "web_fetch"),
    },
    "read": {
        "desc": "分批读长文/小说，更新场景卡、人物卡、伏笔",
        "tools": ("read_long_text", "update_narrative"),
    },
    "ask": {
        "desc": "向用户提问并等待回答",
        "tools": ("ask_user",),
    },
}

_LIST_TOOLS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "list_tools",
        "description": ("展开一组工具的完整定义。默认只带常用工具，"
                        "需要联网/读长文/提问时先展开对应组"),
        "parameters": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "enum": sorted(FOLDED.keys()),
                          "description": "要展开的组名"},
            },
            "required": ["group"],
        },
    },
}


def catalog_text():
    """One line per folded group. Ships on every request, so it stays short.

    The hint differentiates by argument count, because that is what decides
    whether a model can call a tool it cannot see. Measured with only this
    catalog present: the model called web_search correctly (one argument, name
    is obvious), but would have to invent update_narrative's `action` enum out of
    eighteen parameters. So simple groups say "call it directly" and complex ones
    say "expand first" -- telling it to expand everything would spend a 9-20 s
    round trip to save nothing.
    """
    lines = ["工具组（默认未展开，展开用 list_tools；本任务内保持）："]
    for name, spec in FOLDED.items():
        n_args = 0
        for t in spec["tools"]:
            sc = next((x for x in _SCHEMAS
                       if x["function"]["name"] == t), None)
            if sc:
                n_args = max(n_args,
                             len(sc["function"]["parameters"]
                                 .get("properties", {})))
        hint = ("参数简单，可直接按名字调用" if n_args <= 3
                else "参数多，先展开再用")
        lines.append("- %s：%s（%s）" % (name, spec["desc"], hint))
    return "\n".join(lines)

def schemas(expanded=()):
    """Tool definitions for one request.

    `expanded` is the set of group names the model has already asked for. Those
    groups contribute their full schemas; the rest appear only in the catalog
    (which the caller injects as text, see catalog_text).

    Called with no argument this returns the resident set plus list_tools, which
    is what a fresh task starts with.
    """
    by_name = {sc["function"]["name"]: sc for sc in _SCHEMAS}
    out = [by_name[n] for n in RESIDENT if n in by_name]
    out.append(_LIST_TOOLS_SCHEMA)
    for group in expanded or ():
        spec = FOLDED.get(group)
        if not spec:
            continue
        for n in spec["tools"]:
            if n in by_name and by_name[n] not in out:
                out.append(by_name[n])
    return out


def all_schemas():
    """Every schema, resident and folded. Used by /status and tests."""
    return list(_SCHEMAS)


def expand(name, args, ctx):
    """Handle list_tools. Returns (text, group) or (None, None) when not ours."""
    if name != "list_tools":
        return None, None
    group = (args.get("group") or "").strip()
    spec = FOLDED.get(group)
    if not spec:
        return ("错误：未知工具组 %r。可选：%s"
                % (group, ", ".join(sorted(FOLDED))), None)
    names = ", ".join(spec["tools"])
    return ("已展开 %s 组：%s。\n%s\n这些工具的完整定义从下一步开始出现在请求里。"
            % (group, names, spec["desc"]), group)


def _find_files(args, ctx):
    """Find files across the disk via the Everything index.

    Why this rather than globbing: Everything already holds an index of every
    file on C: and D: (2.7M entries here), so a search is a few milliseconds and
    does not depend on the model guessing which directory to start from. The
    alternative -- walking directories in run_cmd -- is seconds per call and
    misses anything outside the guessed root.
    """
    return es.find_files(args, ctx)


# A long command is the single most reliable predictor of a JSON tool-call
# failure. The model has to serialise the whole thing into one JSON string, and
# Python code contains quotes, backslashes and newlines that must survive two
# layers of escaping. When it gets that wrong the SERVER rejects the call before
# the client ever sees it (nlohmann/json parse_error, HTTP 500), so no
# client-side repair can run -- the turn is simply lost.
#
# 400 characters is roughly where a command stops being a one-liner with two
# quoted paths and starts needing a heredoc or a multi-line script.
CMD_SOFT_LIMIT = 400


def _run_cmd(args, ctx):
    cmd = (args.get("cmd") or "").strip()
    if not cmd:
        return "错误：cmd 为空"
    if len(cmd) > CMD_SOFT_LIMIT:
        return (
            "错误：命令过长（%d 字符，上限 %d）。\n"
            "长命令要把引号、反斜杠、换行都塞进 JSON 字符串，"
            "模型很容易序列化出错，而服务端会直接拒绝整轮调用。\n"
            "改用这个顺序：\n"
            "  1. write_file 写一个 .ps1 或 .py 脚本（content 可以用 lines 数组，一行一个元素）\n"
            "  2. run_script 执行它\n"
            "这样命令只是一条路径，不含引号和换行。"
            % (len(cmd), CMD_SOFT_LIMIT))
    cwd = ctx.get("cwd") or os.getcwd()
    if not os.path.isdir(cwd):
        cwd = os.getcwd()
    try:
        cmd = _utf8_safe_cmd(cmd)
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=SHELL_TIMEOUT, cwd=cwd,
            **_spawn_kwargs(),
        )
        parts = []
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        if out:
            parts.append(out)
        if err:
            parts.append("[stderr]\n" + err)
        body = "\n".join(parts) if parts else "(无输出)"
        if p.returncode != 0:
            body = "[exit %d]\n%s" % (p.returncode, body)
        return body
    except subprocess.TimeoutExpired:
        return "错误：命令超时（%d 秒）" % SHELL_TIMEOUT
    except Exception as e:
        return "错误：%r" % e


_GETCONTENT = re.compile(
    r'(Get-Content\s+)((?:"[^"]+"|\'[^\']+\'|\S+))', re.I)


def _utf8_safe_cmd(cmd):
    """Append `-Encoding UTF8` to `Get-Content <path>` calls lacking one.

    Why: `Get-Content` decodes with the system ANSI code page (GBK here), so a
    UTF-8 source file arrives as "鍒涘缓". Setting [Console]::OutputEncoding does
    NOT help -- verified, only the cmdlet's own -Encoding parameter changes how
    the bytes are read.

    Only the simple `Get-Content <path>` form is touched. `-Path x` and other
    parameterised calls are left alone rather than risk producing invalid
    syntax; the model is told to add the flag itself if it hits those.
    """
    if not cmd or "-Encoding" in cmd:
        return cmd

    def rewrite(m):
        head, path = m.group(1), m.group(2)
        # a bare flag immediately after Get-Content means it is parameterised
        if path.startswith("-"):
            return m.group(0)
        return "%s%s -Encoding UTF8" % (head, path)

    try:
        return _GETCONTENT.sub(rewrite, cmd)
    except Exception:
        return cmd


def _read_file(args, ctx):
    path = (args.get("path") or "").strip()
    if not path:
        return "错误：path 为空"
    path = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(path):
        path = os.path.join(ctx.get("cwd") or os.getcwd(), path)
    if not os.path.isfile(path):
        return "错误：文件不存在 %s" % path
    try:
        size = os.path.getsize(path)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(READ_LIMIT)
        note = ""
        if size > len(text.encode("utf-8", "ignore")):
            note = ("[注意：文件 %d 字节，只读到前 %d 字符，末尾未读到。"
                    "需要完整内容请用 run_cmd 分段读]\n" % (size, len(text)))
        return note + text
    except Exception as e:
        return "错误：%r" % e


def _edit_file(args, ctx):
    """Replace an exact snippet in a file.

    write_file overwrites the whole file, so changing one character means
    regenerating everything -- which costs tokens proportional to file size and
    multiplies the chance of the JSON-escaping failure that already kills turns.
    Editing by exact match touches only the lines that actually change.

    Design choices that come from how this model behaves:

      * old_string must appear EXACTLY ONCE unless replace_all is set. A model
        that guesses at surrounding context would otherwise silently edit the
        wrong occurrence, and that kind of damage is invisible until later.

      * A miss is reported with the nearest lines, not just "not found". The
        usual cause is whitespace: the model saw a re-formatted copy. Showing
        what the file actually contains lets it retry correctly in one step.

      * Matching is a plain substring test, so the model does not have to
        reproduce indentation. Replacing "return 1" inside "    return 1" leaves
        the leading spaces alone, which is what you want when the model is
        editing a nested line it saw with different leading whitespace. The
        trade-off is that a partial match is accepted rather than rejected;
        requiring exact lines would reject most real edits for a reason the model
        cannot see.

      * Replacement text is never interpreted -- it is literal, including
        backslashes and dollar signs.

      * The file is read and written as UTF-8 with LF endings, matching
        write_file, and the original line endings are preserved on write so a
        CRLF file does not turn into a mixed-ending mess.
    """
    import difflib

    path = (args.get("path") or "").strip()
    old = args.get("old_string")
    new = args.get("new_string")
    replace_all = bool(args.get("replace_all"))

    if not path:
        return "错误：path 为空"
    if old is None or old == "":
        return ("错误：old_string 为空。要新建文件请用 write_file；"
                "要整段替换请给出被替换的原文。")
    if new is None:
        return "错误：new_string 为空（要删除这段就给空字符串 ""）"

    path = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(path):
        path = os.path.join(ctx.get("cwd") or os.getcwd(), path)
    if not os.path.isfile(path):
        return "错误：文件不存在 %s（要新建请用 write_file）" % path

    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
            raw = f.read()
    except Exception as e:
        return "错误：读取失败 %r" % e

    # Work on a normalised copy for matching so a CRLF file is still editable
    # with the LF strings the model produces, but write back in the original
    # style.
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n") if crlf else raw

    count = text.count(old)
    if count == 0:
        # Give the model something to correct against: the closest region.
        lines = text.splitlines()
        best_i, best_r = -1, 0.0
        probe = old.splitlines()[0] if old.splitlines() else old
        for i, line in enumerate(lines):
            r = difflib.SequenceMatcher(None, line, probe).ratio()
            if r > best_r:
                best_r, best_i = r, i
        if best_i >= 0:
            lo, hi = max(0, best_i - 2), min(len(lines), best_i + 3)
            excerpt = "\n".join("%4d | %s" % (k + 1, lines[k])
                                 for k in range(lo, hi))
            return ("错误：old_string 在文件中找不到。\n"
                    "最接近的位置在第 %d 行附近（相似度 %.0f%%）：\n%s\n\n"
                    "常见原因：缩进、行尾空格、或制表符与空格不一致。"
                    "请复制文件里的原文，或用 read_file 重新确认。"
                    % (best_i + 1, best_r * 100, excerpt))
        return "错误：old_string 在文件中找不到，且没有可参考的近似位置。"

    if count > 1 and not replace_all:
        return ("错误：old_string 在文件中出现 %d 次，无法确定改哪一处。\n"
                "请把 old_string 扩展成包含上下文的唯一片段，"
                "或者显式传 replace_all=true 全部替换。" % count)

    if replace_all:
        updated = text.replace(old, new)
        n_changed = count
    else:
        updated = text.replace(old, new, 1)
        n_changed = 1

    out = updated.replace("\n", "\r\n") if crlf else updated
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(out)
    except Exception as e:
        return "错误：写入失败 %r" % e

    # Report the delta so the model knows what landed without re-reading.
    delta = len(updated) - len(text)
    delta_s = ("+%d" % delta) if delta >= 0 else str(delta)
    return ("已修改 %s（%d 处，%s 字符）\n"
            "改动位置附近：\n%s"
            % (path, n_changed, delta_s,
               _context_after(updated, new, 3)))


def _context_after(text, snippet, n):
    """A few lines around the first occurrence, for the model's confirmation."""
    if not snippet:
        return "（纯删除）"
    i = text.find(snippet)
    if i < 0:
        return "（已写入）"
    lines = text.splitlines()
    # line index of the snippet start
    upto = text[:i].count("\n")
    lo = max(0, upto - 1)
    hi = min(len(lines), upto + snippet.count("\n") + 1 + n)
    return "\n".join("%4d | %s" % (k + 1, lines[k]) for k in range(lo, hi))


def _run_script(args, ctx):
    """Run an existing script file, so the command line stays a bare path.

    This is the counterpart to the length guard in _run_cmd. Anything that would
    need quotes, backslashes or newlines on the command line goes into a file
    first, and the command becomes `run_script({"path": "..."})` -- a JSON string
    with no escapes at all.

    The interpreter follows the extension: .ps1 through PowerShell (bypassing the
    execution policy, which is what would otherwise block it), .py through the
    current Python, .bat/.cmd through cmd.exe. Anything else is rejected rather
    than guessed, because guessing wrong on an interpreter can execute a file
    twice.
    """
    path = (args.get("path") or "").strip()
    if not path:
        return "错误：path 为空"

    path = os.path.expandvars(os.path.expanduser(path))
    cwd = ctx.get("cwd") or os.getcwd()
    if not os.path.isabs(path):
        path = os.path.join(cwd, path)
    if not os.path.isfile(path):
        return "错误：文件不存在 %s（先用 write_file 写它）" % path

    ext = os.path.splitext(path)[1].lower()
    if ext == ".ps1":
        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", path]
    elif ext == ".py":
        argv = [sys.executable, path]
    elif ext in (".bat", ".cmd"):
        argv = ["cmd.exe", "/c", path]
    else:
        return ("错误：不认识的后缀 %s。支持 .ps1 / .py / .bat / .cmd，"
                "其他类型请用 run_cmd" % (ext or "(无后缀)"))

    extra = args.get("args")
    if isinstance(extra, list):
        argv.extend(str(x) for x in extra)

    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=SHELL_TIMEOUT, cwd=cwd or None,
                           **_spawn_kwargs())
        parts = []
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        if out:
            parts.append(out)
        if err:
            parts.append("[stderr]\n" + err)
        body = "\n".join(parts) if parts else "(无输出)"
        if p.returncode != 0:
            body = "[exit %d]\n%s" % (p.returncode, body)
        return body
    except subprocess.TimeoutExpired:
        return "错误：脚本超时（%d 秒）" % SHELL_TIMEOUT
    except Exception as e:
        return "错误：%r" % e


def _write_file(args, ctx):
    path = (args.get("path") or "").strip()
    # `lines` is the low-risk way to write code.
    #
    # A whole file in one `content` string means every quote, backslash and
    # newline has to survive JSON escaping in a single generated token stream,
    # and a mistake anywhere in it kills the call on the server side. An array of
    # lines moves the newlines out of the string entirely -- each element is one
    # line, so the model only has to escape line-local quotes.
    #
    # content still wins when both are given: an explicit full body is a
    # deliberate choice and should not be silently reformatted.
    lines = args.get("lines")
    content = args.get("content")
    if content is None and isinstance(lines, list):
        content = "\n".join("" if x is None else str(x) for x in lines)
        if lines and not content.endswith("\n"):
            content += "\n"

    if not path:
        return "错误：path 为空"
    if content is None:
        return "错误：content 为空（也可以给 lines 数组，一行一个元素）"
    path = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(path):
        path = os.path.join(ctx.get("cwd") or os.getcwd(), path)
    try:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return "已写入 %s（%d 字符）" % (path, len(content))
    except Exception as e:
        return "错误：%r" % e


def _read_long_text(args, ctx):
    """Serve one block of a long text file.

    The MODEL decides whether a task needs this -- a dropdown cannot know
    whether a .txt is a novel or a config dump. Each call advances a persisted
    cursor and returns only the next block, so the window never holds the whole
    file.
    """
    path = (args.get("path") or "").strip()
    if not path:
        return "错误：path 为空"
    path = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(path):
        path = os.path.join(ctx.get("cwd") or os.getcwd(), path)
    if not os.path.isfile(path):
        return "错误：文件不存在 %s" % path

    # per-turn ceiling: without this a model that has lost track of its progress
    # can pull block after block in one turn, and each one displaces the
    # conversation history it needed to stay oriented
    used = int(ctx.get("reads_this_turn", 0))
    if used >= MAX_READS_PER_TURN and not args.get("reset"):
        return ("【本轮到上限 %d 块】\n"
                "请先把已读内容总结给用户，或直接回答。"
                "要继续读请在下一个任务里调用。" % MAX_READS_PER_TURN)
    ctx["reads_this_turn"] = used + 1

    if args.get("reset"):
        reader_mod.reset(path)

    blocks, info = reader_mod.open_text(path)
    if not info.get("ok"):
        return "错误：%s" % info.get("error")

    text, meta = reader_mod.prompt_block(path)
    if meta.get("done") and not text:
        return ("读完了。文件共 %d 块，已全部读过。\n"
                "如需重读请再次调用并传 reset=true。" % meta.get("total", 0))

    # surface the per-file profile switch so the caller knows the budget shape
    ctx["profile"] = "novel"

    pos, total = meta["pos"], meta["total"]
    remaining = total - pos
    body = reader_mod.prompt_block.__doc__  # noqa: F841  (keep lints quiet)

    # The progress line is deliberately verbose: tool output gets trimmed from
    # the message history after two turns (otherwise the window overflows), so
    # the model loses "where am I". Restating it in every reply is what stops it
    # re-reading blocks it has already covered.
    header = ("【阅读进度 %d/%d 块 | 剩余 %d 块】\n"
              "（游标只前进不后退：本次是第 %d 块，下次调用会给第 %d 块。"
              "不要重复调用去「重读」已读内容。）"
              % (pos, total, remaining, pos, pos + 1))

    if meta.get("done"):
        header = ("【阅读完成 %d/%d 块】\n"
                  "（全文已读完，继续调用只会收到同样的提示。）" % (pos, total))

    return "%s\n\n%s" % (header, text)


# Individual narrative fields are capped: a very long single argument makes the
# model's tool-call JSON go unstable (observed: "Failed to parse tool call
# arguments as JSON ... syntax error at column 211"), and long fields are also
# useless for retrieval.
FIELD_CHAR_CAP = 300


def _cap(text, limit=FIELD_CHAR_CAP):
    s = str(text or "").strip()
    return s[:limit]


def _split_csv(text):
    """Split a comma-separated field, tolerating CJK and full-width commas."""
    if not text:
        return []
    import re as _re
    parts = _re.split(r"[,，、;；\n]+", str(text))
    return [p.strip() for p in parts if p.strip()]


def _update_narrative(args, ctx):
    """Write back narrative state after reading a block.

    One tool with an `action` discriminator rather than five separate tools:
    every write happens at the same moment (right after a block is read), so
    splitting them would cost five schema descriptions for no benefit -- and on
    an 8K window, tool schemas are the scarcest tokens after the source text.

    The two rules the source material insists on are enforced here, not trusted
    to the model:
      * relations are appended with `since`, never overwritten
      * character knowledge and reader-only knowledge stay in separate fields
    """
    action = (args.get("action") or "").strip()

    # infer the action when the model omits it: the fields it did supply are an
    # unambiguous signal, and failing here would waste a whole inference step on
    # an argument the model very nearly got right
    if not action:
        if args.get("fid") or args.get("resolved_at"):
            action = "resolve"
        elif args.get("desc"):
            action = "plant"
        elif args.get("with_who"):
            action = "relation"
        elif args.get("name"):
            action = "entity"
        elif args.get("scene") or args.get("cast") or args.get("conflict") \
                or args.get("last"):
            action = "state"
    if not action:
        return "错误：action 为空，且无法从参数推断"

    try:
        if action == "state":
            nv.set_state(scene=_cap(args.get("scene")),
                         cast=_cap(args.get("cast"), 120),
                         conflict=_cap(args.get("conflict")),
                         last=_cap(args.get("last")))
            cur = nv.parse_state()
            return "场景卡已更新：SCENE=%s | CAST=%s | CONFLICT=%s" % (
                cur.get("scene", "-"), cur.get("cast", "-"),
                cur.get("conflict", "-"))

        if action == "entity":
            name = (args.get("name") or "").strip()
            if not name:
                return "错误：name 为空"
            nv.upsert_entity(
                name,
                traits=[_cap(x, 24) for x in _split_csv(args.get("traits"))][:8],
                knowledge=[_cap(x, 60) for x in _split_csv(args.get("knowledge"))][:8],
                unknown_to_character=[_cap(x, 60)
                                      for x in _split_csv(args.get("unknown"))][:8])
            e = nv.load_entities().get(name) or {}
            return ("人物卡 %s 已更新：性格=%s 已知=%s 未知=%s"
                    % (name, "/".join(e.get("traits") or []) or "-",
                       "/".join(e.get("knowledge") or []) or "-",
                       "/".join(e.get("unknown_to_character") or []) or "-"))

        if action == "relation":
            src_name = (args.get("name") or "").strip()
            dst = (args.get("with_who") or "").strip()
            if not src_name or not dst:
                return "错误：relation 需要 name 和 with_who"
            nv.add_relation(
                src_name, dst,
                _cap(args.get("rtype") or "关系", 20),
                _cap(args.get("status") or "active", 40),
                _cap(args.get("since") or "当前", 24))
            live = nv.current_relations(src_name)
            txt = "; ".join("%s(%s)=%s" % (r["with"], r["type"], r["status"])
                            for r in live if r.get("with") == dst)
            return "关系已追加（历史保留）：%s → %s 当前状态 %s" % (
                src_name, dst, txt or "-")

        if action == "plant":
            desc = _cap(args.get("desc"), 120)
            if not desc:
                return "错误：desc 为空"
            fid = nv.plant_foreshadow(desc, _cap(args.get("planted") or "当前", 24))
            return "已埋伏笔 %s：%s（共 %d 条未解决）" % (
                fid, desc, len(nv.unresolved()))

        if action == "resolve":
            fid = (args.get("fid") or "").strip()
            if not fid:
                return "错误：fid 为空"
            r = nv.resolve_foreshadow(fid,
                                      _cap(args.get("resolved_at") or "当前", 24),
                                      _cap(args.get("payoff")))
            if not r:
                return "错误：未找到伏笔 %s" % fid
            return "伏笔 %s 已回收：%s（剩余 %d 条未解决）" % (
                fid, r.get("payoff") or "-", len(nv.unresolved()))

        return "错误：未知 action %s" % action
    except Exception as e:
        return "错误：%r" % e


def _web_search(args, ctx):
    """Search the web. Failures are reported, never raised."""
    import web as web_mod

    query = (args.get("query") or "").strip()
    if not query:
        return "错误：query 为空"
    limit = args.get("max_results") or 5
    try:
        limit = max(1, min(10, int(limit)))
    except Exception:
        limit = 5

    results, meta = web_mod.search(query, max_results=limit)
    if not meta.get("ok"):
        return ("搜索失败：%s\n"
                "（本机可访问 bing.com 和 github.com；duckduckgo / wikipedia / "
                "huggingface 会连接超时，换关键词或改用 web_fetch 直接给 URL）"
                % meta.get("error", "未知错误"))

    lines = ["[%s 结果 %d 条，%d ms]" % (meta.get("engine", "?"),
                                         meta.get("count", 0),
                                         meta.get("elapsed_ms", 0))]
    for i, r in enumerate(results, 1):
        lines.append("\n%d. %s" % (i, r["title"]))
        lines.append("   %s" % r["url"])
        if r.get("snippet"):
            lines.append("   %s" % r["snippet"])
    lines.append("\n（要读正文请对某个 URL 调 web_fetch）")
    return "\n".join(lines)


def _web_fetch(args, ctx):
    """Fetch a URL as readable text."""
    import web as web_mod

    url = (args.get("url") or "").strip()
    if not url:
        return "错误：url 为空"
    try:
        max_chars = int(args.get("max_chars") or 12000)
    except Exception:
        max_chars = 12000

    text, meta = web_mod.fetch(url, max_chars=max_chars)
    if not meta.get("ok"):
        return ("抓取失败：%s\n"
                "（status=%s，用时 %d ms。403 表示站点反爬；超时表示该站不可达）"
                % (meta.get("error", "未知"),
                   meta.get("status", "-"), meta.get("elapsed_ms", 0)))

    head = "[%s | %d 字符 | %d ms%s]" % (
        meta.get("title") or meta.get("url", "")[:60],
        meta.get("raw_chars", len(text)),
        meta.get("elapsed_ms", 0),
        "，已截断" if meta.get("truncated") else "")
    return head + "\n\n" + text


def _ask_user(args, ctx):
    """Ask the user a question and block until they answer.

    The agent runs on a worker thread, so this cannot show a dialog directly --
    Qt widgets must live on the GUI thread. Instead it hands the question to the
    callback the host put in ctx["ask"] and waits on an Event. The host is
    responsible for surfacing the question and settling the event.

    A missing callback is treated as "no way to ask": returning a plain refusal
    is far better than hanging the agent forever.
    """
    question = (args.get("question") or "").strip()
    if not question:
        return "错误：question 为空"

    asker = ctx.get("ask")
    if not callable(asker):
        return ("无法提问：当前没有交互通道。"
                "请基于已有信息继续，或直接说明需要哪些信息。")

    raw_opts = (args.get("options") or "").strip()
    options = []
    if raw_opts:
        import re as _re
        options = [o.strip() for o in _re.split(r"[,，、/|]+", raw_opts) if o.strip()]
        options = options[:8]        # more than this is a wall, not a choice
    allow_free = args.get("allow_free_text")
    if allow_free is None:
        allow_free = True

    try:
        answer = asker(question, options, bool(allow_free),
                       int(ctx.get("ask_timeout", 600)))
    except Exception as e:
        return "提问失败：%r" % e

    if answer is None or not str(answer).strip():
        return "用户没有回答（已跳过）。请基于已有信息继续，或自行做出合理假设。"
    return "用户回答：%s" % str(answer).strip()


def _final_answer(args, ctx):
    return (args.get("text") or "").strip()


_HANDLERS = {
    "run_cmd": _run_cmd,
    "run_script": _run_script,
    "read_file": _read_file,
    "find_files": _find_files,
    "write_file": _write_file,
    "edit_file": _edit_file,
    "read_long_text": _read_long_text,
    "web_search": _web_search,
    "ask_user": _ask_user,
    "web_fetch": _web_fetch,
    "update_narrative": _update_narrative,
    "final_answer": _final_answer,
}


def build(cwd):
    """Return the execution context handed to every handler.

    Also carries per-turn bookkeeping (read budget, profile) so a runaway loop
    of read_long_text calls has a ceiling instead of burning the whole window.
    """
    return {"cwd": cwd or os.getcwd(),
            "reads_this_turn": 0,
            "profile": "general"}


# A single turn should not read more than this many blocks. Beyond it the model
# is almost certainly looping (re-reading or over-reading) rather than answering,
# and every block costs ~2500 tokens of window plus an inference step.
MAX_READS_PER_TURN = int(os.environ.get("BONSAI_MAX_READS_PER_TURN", "5"))


def execute(name, args, ctx):
    """Run one tool.

    Returns (result_text, is_final, meta). is_final is True only for
    final_answer, which ends the step loop.
    """
    if name == "final_answer":
        text = _final_answer(args, ctx)
        return text, True, {"text": text}

    fn = _HANDLERS.get(name)
    if not fn:
        # Listing what exists costs a few tokens and saves a guessing round.
        # "未知工具 web_serch" alone leaves the model to try again blind.
        known = sorted(_HANDLERS.keys())
        return ("错误：没有名为 %r 的工具。可用：%s"
                % (name, ", ".join(known))), False, {}
    try:
        return fn(args, ctx), False, {}
    except Exception as e:
        return "错误：%r" % e, False, {}


if __name__ == "__main__":
    print(json.dumps(_SCHEMAS, ensure_ascii=False, indent=2))
