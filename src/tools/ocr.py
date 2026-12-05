# ocr.py - text extraction from images via RapidOCR
#
# Why RapidOCR instead of the alternatives:
#   * Windows.Media.Ocr needs winsdk, which has no wheel for Python 3.12
#   * Tesseract needs a separate system install and its Chinese model is weak
#   * WeChat ships WeChatOcr.bin, but it is a private binary blob, not ONNX
#   RapidOCR runs on onnxruntime, which this machine already had, so it cost one
#   package and no external installer. Models ship inside the wheel (~15 MB).
#
# Measured here: import 0.2 s, engine init 0.4 s, inference 0.8-3 s for a
# 700x200 image. The engine is cached because init is not free and the model is
# read-only.
import os
import threading
from datetime import datetime

_lock = threading.Lock()
_engine = None
_engine_error = None

# A pasted screenshot is usually text the user wants to ask about, so the
# extracted text is capped rather than dumped wholesale into the 8K window.
MAX_CHARS = int(os.environ.get("BONSAI_OCR_MAX_CHARS", "4000"))


def available():
    """Is RapidOCR importable? Checked without paying the init cost."""
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def _get_engine():
    global _engine, _engine_error
    with _lock:
        if _engine is not None:
            return _engine
        if _engine_error is not None:
            return None
        try:
            from rapidocr_onnxruntime import RapidOCR
            _engine = RapidOCR()
            return _engine
        except Exception as e:
            _engine_error = repr(e)
            return None


def read_text(image_path, max_chars=None):
    """Return (text, meta).

    Text is joined in reading order -- RapidOCR returns boxes sorted top-to-bottom
    and left-to-right, so a plain join reproduces the visual layout closely
    enough for a chat prompt.
    """
    import time

    if not image_path or not os.path.isfile(image_path):
        return "", {"ok": False, "error": "图片不存在"}

    eng = _get_engine()
    if eng is None:
        return "", {"ok": False,
                    "error": "RapidOCR 不可用：%s" % (_engine_error or "未安装")}

    t0 = time.time()
    try:
        result, elapse = eng(image_path)
    except Exception as e:
        return "", {"ok": False, "error": repr(e)}

    if not result:
        return "", {"ok": True, "lines": 0, "chars": 0,
                    "elapsed_ms": int((time.time() - t0) * 1000),
                    "note": "图中未识别到文字"}

    limit = max_chars or MAX_CHARS
    lines = []
    conf_sum = 0.0
    for box, text, score in result:
        t = (text or "").strip()
        if not t:
            continue
        lines.append(t)
        conf_sum += float(score or 0)

    text = "\n".join(lines)
    truncated = len(text) > limit
    if truncated:
        text = text[:limit] + "\n…（已截断，原文 %d 字符）" % len(text)

    return text, {
        "ok": True,
        "lines": len(lines),
        "chars": len(text),
        "truncated": truncated,
        "avg_confidence": round(conf_sum / max(1, len(lines)), 3),
        "elapsed_ms": int((time.time() - t0) * 1000),
    }


def describe(image_path, max_chars=None):
    """OCR plus a short human-readable summary line for the UI."""
    text, meta = read_text(image_path, max_chars)
    if not meta.get("ok"):
        meta["summary"] = "识别失败：%s" % meta.get("error", "?")
    elif not text:
        meta["summary"] = "图中未识别到文字"
    else:
        meta["summary"] = "识别到 %d 行 / %d 字符，置信度 %.2f，耗时 %d ms" % (
            meta["lines"], meta["chars"], meta.get("avg_confidence", 0),
            meta["elapsed_ms"])
    return text, meta


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("usage: ocr.py <image>")
        print("available:", available())
        sys.exit(0)

    p = sys.argv[1]
    t0 = datetime.now()
    text, meta = describe(p)
    print("汇总:", meta.get("summary"))
    print("-" * 50)
    print(text if text else "(无文本)")
