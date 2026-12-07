"""把 Everything 做成 bonsai 的工具。

实测确认的接口（Everything 1.4.1.1009，HTTP 服务）：
  GET http://127.0.0.1:PORT/?search=<q>&json=1&count=N&path_column=1
  - search   支持 Everything 原生语法，路径限定写在这里：
               "D:\\Tools\\bonsai-agent\\ *.py"  -> 只在该目录下找
  - path_column=1  返回完整 path（不加只有 name）
  - path=...       参数无效（实测），不要用

为什么值得接：
  索引里 273 万条记录，查询是毫秒级。模型要用「找文件」能力时，
  系统自带的 glob 只能扫已知目录，而 Everything 是全盘索引。

设计：
  find_files(query, dir=None, limit=20)
    - dir 给了就拼成 "<dir> <query>" 的 Everything 语法
    - 返回相对/绝对路径列表，供模型接着 read_file / edit_file
    - 服务不可用时返回明确错误，不静默失败
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

# Everything 的 HTTP 端口。我们把它配到了 8089（避开 80 的占用）。
# 环境变量可覆盖，便于将来换端口。
DEFAULT_PORT = int(os.environ.get("EVERYTHING_HTTP_PORT", "8089"))
DEFAULT_HOST = os.environ.get("EVERYTHING_HTTP_HOST", "127.0.0.1")

# 查询超时：本地索引，正常 <50ms。3 秒还没回来说明服务有问题。
TIMEOUT = 3.0


class EverythingUnavailable(RuntimeError):
    """HTTP 服务没开，或端口不通。"""


def _base():
    return "http://%s:%d" % (DEFAULT_HOST, DEFAULT_PORT)


def available():
    """服务是否可用。一次轻量查询，不做全量探测。"""
    try:
        _query("*", limit=1)
        return True
    except Exception:
        return False


def _query(search, limit=1, offset=0):
    params = {
        "search": search,
        "json": "1",
        "count": str(max(1, int(limit))),
        "offset": str(max(0, int(offset))),
        # without this the result has only type+name, and a name is useless
        # for opening the file
        "path_column": "1",
    }
    url = _base() + "/?" + urllib.parse.urlencode(params, safe=":\\*")
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        raise EverythingUnavailable(
            "连不上 Everything 的 HTTP 服务（%s:%d）。"
            "确认 Everything 在运行且开启了 HTTP 服务"
            "（配置项 http_server_enabled=1，端口 %d）。原因：%s"
            % (DEFAULT_HOST, DEFAULT_PORT, DEFAULT_PORT, e))
    except Exception as e:
        raise EverythingUnavailable("Everything 查询失败：%r" % (e,))

    try:
        return json.loads(body)
    except Exception:
        raise EverythingUnavailable("Everything 返回的不是 JSON：%r" % body[:120])


def _join_query(query, directory):
    """把目录限定拼成 Everything 的搜索语法。

    实测：path= 参数无效，必须把路径写进 search。
    格式是 "<路径> <查询>"，中间一个空格，路径末尾不要加反斜杠。
    """
    q = (query or "").strip() or "*"
    if not directory:
        return q
    d = directory.rstrip("\\/")
    return "%s %s" % (d, q)


def find_files(args, ctx):
    """Tool handler: find files by name/pattern across the whole disk."""
    query = (args.get("query") or "").strip()
    directory = (args.get("dir") or "").strip() or None
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(200, limit))

    if not query:
        return "错误：query 为空。给个文件名或通配符，例如 *.py 或 report"

    # 相对目录按任务 cwd 解析，和 read_file 的行为一致
    if directory and not os.path.isabs(directory):
        directory = os.path.join(ctx.get("cwd") or os.getcwd(), directory)

    full = _join_query(query, directory)
    try:
        data = _query(full, limit=limit)
    except EverythingUnavailable as e:
        return "错误：%s" % e

    total = data.get("totalResults") or 0
    rows = data.get("results") or []
    if not total:
        hint = ""
        if directory:
            hint = "（限定在 %s 下）" % directory
        return "没有找到匹配 %r 的文件%s。换个写法试试，例如 *.py 或部分文件名。" \
            % (query, hint)

    lines = []
    for r in rows:
        name = r.get("name") or ""
        path = r.get("path") or ""
        if path:
            lines.append(os.path.join(path, name))
        else:
            lines.append(name)

    body = "\n".join(lines)
    head = "找到 %d 个（显示 %d 个）" % (total, len(lines))
    if total > len(lines):
        head += "；要更多就把 limit 调大"
    return "%s：\n%s" % (head, body)


# ---------------------------------------------------------------- schema
SCHEMA = {
    "type": "function",
    "function": {
        "name": "find_files",
        "description": ("全盘按文件名找文件（Everything 索引，毫秒级）。"
                        "找路径时先用它，不要用 run_cmd 扫目录"),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "文件名或通配符，如 *.py、report、config.*",
                },
                "dir": {
                    "type": "string",
                    "description": "可选，只在这个目录下找",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回多少条，默认 20，上限 200",
                },
            },
            "required": ["query"],
        },
    },
}


if __name__ == "__main__":
    import sys
    if not available():
        print("Everything HTTP 不可用（%s）" % _base())
        sys.exit(1)
    for q, d, desc in (
        ("*.py", r"D:\Tools\bonsai-agent\src\core", "core 下的 py"),
        ("Everything.exe", None, "全盘找 Everything.exe"),
        ("*.md", r"D:\Tools\bonsai-agent\docs", "docs 下的 md"),
    ):
        print("=== %s ===" % desc)
        print(find_files({"query": q, "dir": d, "limit": 5}, {}))
        print()
