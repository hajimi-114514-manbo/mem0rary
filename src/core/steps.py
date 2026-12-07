"""How many agent steps a task may take.

One place, read by every entry point. It used to be a literal 10 in three
places: harness.py had an env var, the GUI hard-coded 10, and the API defaulted
to 10. Setting BONSAI_MAX_STEPS therefore only affected the CLI -- the GUI
ignored it, which is why the limit looked fixed.

Not a token budget. Measured on this machine: a short tool call adds ~60 tokens
to the request, so the 8192-token window would carry 116 steps before the
7200-token safety line. The limit is a runaway guard, not a context constraint.
When a tool returns a lot (read_file, read_long_text) the window does become the
binding constraint, and _enforce_window / _trim_tool_history archive the old
results -- so raising this does not overflow anything.

Default 10 is kept because a step costs 9-20 s on this card. A task that
legitimately needs 30 steps is usually stuck in a loop, and 30 steps of that is
8-10 minutes of the user watching.
"""
import os

DEFAULT_STEPS = 10
MIN_STEPS = 1
MAX_STEPS = 60          # hard ceiling: a runaway must not run forever


def resolve(value=None):
    """Steps for one request: explicit value > env var > default."""
    n = None
    if value is not None:
        try:
            n = int(value)
        except (TypeError, ValueError):
            n = None
    if n is None:
        try:
            n = int(os.environ.get("BONSAI_MAX_STEPS", "") or DEFAULT_STEPS)
        except (TypeError, ValueError):
            n = DEFAULT_STEPS
    return max(MIN_STEPS, min(MAX_STEPS, n))
