# theme.py - soft dark palette for Bonsai
#
# Derived from 木偶工作室 (muppet_studio/ui_theme.py) but with the edges taken
# off: larger radii, no hard 1px borders, lower-contrast dividers, and a muted
# accent. The studio's palette is built for a canvas app where crisp separators
# matter; a chat window reads better softer.
import sys


PALETTES = {
    "dark": {
        # The window's see-through effect comes from setWindowOpacity() on the
        # whole window, NOT from alpha here. Keeping these opaque is what preserves
        # text contrast: a translucent fill would compound with the window opacity
        # and make body text sit on a washed-out background.
        # Opaque here on purpose: translucency is applied to the whole window by
        # the compositor (LWA_ALPHA), not by painting with alpha. Painting with
        # alpha as well would compound and wash the text out.
        # transparent: the BlurBackdrop widget underneath paints a blurred capture
        # of the desktop plus a dark tint. Any opaque fill here would cover it.
        "window_bg": "transparent",
        "window_flat": "#1a1d24",
        "panel_bg": "#232835",
        "panel_border": "#2b3040",
        "card_bg": "#212530",
        # the transcript sits darker than the panels so long text reads as content
        # on a surface rather than floating on the window
        "canvas_bg": "#0e1015",
        "thumb_bg": "#181b22",
        "text": "#c2cad6",
        "text_dim": "#8790a0",
        "text_hi": "#eef2f8",
        "text_mute": "#6a7385",
        "accent": "#5b8def",
        "accent_hover": "#7aa3f2",
        "accent_soft": "rgba(91,141,239,0.16)",
        "split_handle": "#2b3040",
        "row_bg": "#252a36",
        # Interactive controls (buttons, inputs, combo boxes, list rows) get their
        # own translucent fill on top of the already-translucent window. Without
        # it they read as flat text floating on the background -- there is no
        # affordance separating "I can click this" from "this is a label".
        #
        # 50% of a lighter tone, not 50% of the existing one: the window itself is
        # at 0.90 alpha, so compounding a dark colour with another alpha just
        # makes a muddier dark. Brightening raises contrast against the desktop
        # showing through.
        # Controls are opaque at rest and DROP to 0.90 alpha while interacted
        # with. Reversing the usual direction (transparent -> opaque on hover) is
        # deliberate: the window is already 0.95 alpha, so a translucent control
        # has no edge against it. Full-strength fill at rest makes the control
        # unmistakably a control; dipping to 0.90 on hover gives visible feedback
        # and lets a hint of the desktop through exactly when attention is on it.
        "control_bg": "rgba(58,64,80,1.0)",
        "control_bg_hover": "rgba(72,80,100,0.90)",
        "control_bg_pressed": "rgba(44,49,62,0.90)",
        "control_border": "rgba(255,255,255,0.10)",
        "row_hover": "#2a3040",
        "row_press": "#303748",
        "ok": "#5cc99a",
        "warn": "#dcb56a",
        "err": "#d97878",
        "divider": "#262b38",
    },
    "light": {
        "window_bg": "#f7f8fa",
        "window_flat": "#ffffff",
        "panel_bg": "#ffffff",
        "panel_border": "#e6e9ee",
        "card_bg": "#ffffff",
        "canvas_bg": "#fafbfc",
        "thumb_bg": "#f0f2f5",
        "text": "#3a4351",
        "text_dim": "#78818f",
        "text_hi": "#1a1f28",
        "text_mute": "#a0a8b4",
        "accent": "#4a7bdb",
        "accent_hover": "#3a68c4",
        "accent_soft": "rgba(74,123,219,0.12)",
        "split_handle": "#e6e9ee",
        "row_bg": "#f2f4f7",
        "row_hover": "#eaedf2",
        "row_press": "#e0e5ec",
        "ok": "#3aa87a",
        "warn": "#c19340",
        "err": "#c86060",
        "divider": "#eef1f4",
        # Control surfaces. These four were referenced by the stylesheet but only
        # defined in the dark palette, so switching to light left the properties
        # empty and controls rendered as transparent or pure black. Values keep
        # the same relationship as dark: slightly lighter than the panel, darker
        # on press, with a faint border.
        "control_bg": "#f4f6f9",
        "control_bg_hover": "#e8ecf1",
        "control_bg_pressed": "#dfe4eb",
        "control_border": "rgba(0,0,0,0.08)",
    },
}

_MODE = "dark"


def set_mode(mode):
    global _MODE
    _MODE = mode if mode in PALETTES else "dark"


def mode():
    return _MODE


def is_light():
    return _MODE == "light"


def t(key, default=""):
    return PALETTES[_MODE].get(key, default)


def qcolor(key):
    from PySide6.QtGui import QColor
    v = t(key)
    if v.startswith("rgba"):
        nums = v[v.index("(") + 1: v.index(")")].split(",")
        r, g, b = (int(float(x)) for x in nums[:3])
        a = int(float(nums[3]) * 255) if len(nums) > 3 else 255
        return QColor(r, g, b, a)
    return QColor(v)


# ---------------------------------------------------------------- stylesheet
def qss():
    """Soft global stylesheet.

    Softening decisions, all of which cut perceived sharpness:
      * 10 px radii on panels, 8 px on controls (was 6-8)
      * borders dropped on panels; separation comes from background contrast
      * 1 px dividers at --divider, a near-background tone rather than a line
      * accent desaturated from #4d88ff to #5b8def
      * generous padding so text never touches an edge
    """
    return """
QWidget {{
    background-color: {window_bg};
    color: {text};
    /* "Microsoft YaHei UI" has visibly lighter stems than plain YaHei at the
       same size; Segoe UI Variable is only used for latin glyphs it owns. */
    font-family: "Microsoft YaHei UI Light", "Microsoft YaHei UI",
                 "Segoe UI Variable Text", "Segoe UI", "PingFang SC", sans-serif;
    font-size: 13px;
    font-weight: 400;
}}
QMainWindow {{ background-color: {window_bg}; }}
/* A dialog gets its own surface: it has no backdrop widget behind it, so the
   transparent window_bg that works for the main window resolves to plain black
   here. panel_bg is the lightest of the three surfaces and reads as a panel
   rather than a hole. */
QDialog {{ background-color: {panel_bg}; }}

QFrame#panel {{
    /* semi-transparent so the frosted backdrop reads through; 0.72 keeps body
       text solid over any wallpaper */
    background-color: rgba(26,30,40,0.69);
    border: 1px solid rgba(255,255,255,0.05);
    border-radius: 12px;
}}

/* transparent everywhere: the global QWidget rule paints window_bg, which
   would otherwise show through as a dark band across every panel */
QLabel {{ background-color: transparent; }}

QLabel#title  {{
    color: {text_hi};
    font-size: 14px;
    font-weight: 500;
    letter-spacing: 0.3px;
}}
QLabel#dim    {{ color: {text_dim}; }}
QLabel#mute   {{ color: {text_mute}; font-size: 12px; }}

QPushButton {{
    background-color: {control_bg};
    border: 1px solid {control_border};
    border-radius: 7px;
    padding: 5px 12px;
    min-height: 26px;
    max-height: 30px;
    color: {text};
}}
QPushButton:hover   {{ background-color: {control_bg_hover}; }}
QPushButton:pressed {{ background-color: {control_bg_pressed}; }}
QPushButton:disabled{{ color: {text_mute}; background-color: rgba(30,34,44,0.35); }}

QPushButton#accent {{
    background-color: {accent};
    color: #ffffff;
    font-weight: 500;
}}
QPushButton#accent:hover   {{ background-color: {accent_hover}; }}
QPushButton#accent:disabled{{ background-color: {row_bg}; color: {text_mute}; }}

QToolButton {{
    background-color: {control_bg};
    border: none;
    border-radius: 7px;
    padding: 4px 10px;
    min-height: 24px;
    color: {text_dim};
}}
QToolButton:hover   {{ background-color: {control_bg_hover}; color: {text_hi}; }}
QToolButton:pressed {{ background-color: {control_bg_pressed}; }}

QFrame#thinkBox {{
    background-color: {window_flat};
    border: none;
    border-left: 2px solid {split_handle};
    border-radius: 6px;
}}
QToolButton#thinkToggle {{
    background: transparent;
    border: none;
    padding: 0;
    color: {text_mute};
    font-size: 12px;
    text-align: left;
}}
QToolButton#thinkToggle:hover {{ color: {text_dim}; }}
QLabel#thinkBody {{
    color: {text_mute};
    font-size: 12px;
    line-height: 150%;
    padding-left: 2px;
}}

QToolButton#iconRound {{
    background-color: transparent;
    border: none;
    border-radius: 12px;
    padding: 0;
    color: {text_dim};
    font-size: 15px;
}}
QToolButton#iconRound:hover {{
    background-color: {row_hover};
    color: {text_hi};
}}
QToolButton#iconRound:pressed {{
    background-color: {row_press};
}}
QToolButton#iconRound:checked {{
    background-color: {accent_soft};
    color: {accent};
}}

QLineEdit {{
    background-color: rgba(38,43,55,0.86);
    border: 1px solid transparent;
    border-radius: 10px;
    padding: 9px 12px;
    color: {text_hi};
    selection-background-color: {accent};
}}
/* focus uses a soft tint plus a low-contrast ring instead of a full-strength
   1px accent border, which read as a hard blue frame around the whole field */
QLineEdit:hover {{
    background-color: {control_bg_hover};
}}
QLineEdit:focus {{
    border: 1px solid {split_handle};
    background-color: {control_bg_hover};
}}
QLineEdit:focus:hover {{ border-color: {split_handle}; }}

QTextEdit {{
    /* follows canvas_bg now; the hardcoded rgba stopped tracking the palette */
    background-color: {canvas_bg};
    border: none;
    border-radius: 12px;
    padding: 12px 14px;
    color: {text};
    font-family: "Microsoft YaHei UI", "Segoe UI Variable Text", "Segoe UI",
                 "PingFang SC", sans-serif;
    font-size: 13px;
    line-height: 160%;
    selection-background-color: {accent};
}}

QComboBox {{
    /* Matches QToolButton in colour AND box: no border at all, dim text, same
       padding and radius, same content height.

       A 1px border was kept at first to preserve the box model, but QSS adds
       borders on top of min-height while QToolButton has none, so the combo
       measured 2px taller and its 13px text sat in a 26px area instead of 34 --
       same widget height, visibly different text block. Dropping the border puts
       both at min-height 24 + padding 8 = 32 content height. */
    background-color: {control_bg};
    border: none;
    border-radius: 7px;
    padding: 4px 10px;
    min-height: 24px;
    color: {text_dim};
}}
QComboBox:hover {{
    background-color: {control_bg_hover};
    color: {text};
}}
QComboBox:on {{
    background-color: {control_bg_hover};
    color: {text};
}}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{
    background-color: {panel_bg};
    border: 1px solid {divider};
    border-radius: 8px;
    selection-background-color: {accent_soft};
    color: {text};
    padding: 4px;
    outline: none;
}}

QListWidget {{
    background-color: rgba(16,18,24,0.60);
    border: none;
    border-radius: 10px;
    outline: none;
    padding: 4px;
}}
QListWidget::item {{
    padding: 7px 9px;
    border-radius: 7px;
    color: {text_dim};
}}
QListWidget::item:hover    {{ background-color: {row_hover}; color: {text}; }}
QListWidget::item:selected {{ background-color: {accent_soft}; color: {text_hi}; }}

QScrollBar:vertical {{
    background: transparent; width: 12px; margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {row_hover}; border-radius: 4px; min-height: 36px;
}}
QScrollBar::handle:vertical:hover {{ background: {text_mute}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}

QScrollBar:horizontal {{
    background: transparent; height: 12px; margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: {row_hover}; border-radius: 4px; min-width: 36px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}

QSplitter::handle {{ background-color: transparent; width: 8px; }}

QStatusBar {{
    background-color: {window_bg};
    color: {text_mute};
    border-top: 1px solid {divider};
}}
QStatusBar::item {{ border: none; }}

QToolTip {{
    background-color: {panel_bg};
    color: {text};
    border: 1px solid {divider};
    border-radius: 6px;
    padding: 6px 8px;
}}

QMenu {{
    background-color: {panel_bg};
    border: 1px solid {divider};
    border-radius: 8px;
    padding: 6px;
}}
QMenu::item {{ padding: 6px 20px; border-radius: 6px; }}
QMenu::item:selected {{ background-color: {accent_soft}; }}

QFileDialog {{ background-color: {window_bg}; }}
""".format(**PALETTES[_MODE])
