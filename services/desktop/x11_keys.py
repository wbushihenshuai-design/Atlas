"""XTEST 键位映射：键名/字符 → keysym（纯数据 + 纯函数，不 import Xlib）。

为什么单独成文件：键名解析与字符映射是纯逻辑，真后端注入失败时也能单测；放在这里
让 ``x11.py`` 只负责"keysym → keycode → fake_input"的 IO。keysym 数值取自 X11 协议
头 ``keysymdef.h``（协议级冻结常量），所以运行期不需要 ``import Xlib.XK`` —— 也就
不会让本模块在没有 X11 的机器（Windows 开发机、无 pyatspi 容器）上 import 失败。

为什么大写/符号要补 Shift：``keysym_to_keycode(0x41)`` 与 ``0x61`` 返回同一个物理
键码，不带 Shift 只会打出小写 ``a``。按美式布局补 Shift 是"不用剪贴板"前提下最可靠
的路径；中文等非 ASCII 不在此表内，由调用方返回 ``UNSUPPORTED_TEXT``，绝不静默丢字符。
"""
from __future__ import annotations

from typing import Any

# X11 修饰键 keysym（keysymdef.h，冻结常量）。
SHIFT_KEYSYM = 0xFFE1

MODIFIER_KEYSYMS: dict[str, int] = {
    "ctrl": 0xFFE3,
    "control": 0xFFE3,
    "lctrl": 0xFFE3,
    "rctrl": 0xFFE4,
    "shift": SHIFT_KEYSYM,
    "lshift": SHIFT_KEYSYM,
    "rshift": 0xFFE2,
    "alt": 0xFFE9,
    "option": 0xFFE9,
    "ralt": 0xFFEA,
    "super": 0xFFEB,
    "meta": 0xFFEB,
    "win": 0xFFEB,
    "cmd": 0xFFEB,
    "command": 0xFFEB,
}

NAMED_KEYSYMS: dict[str, int] = {
    "enter": 0xFF0D,
    "return": 0xFF0D,
    "tab": 0xFF09,
    "escape": 0xFF1B,
    "esc": 0xFF1B,
    "space": 0x0020,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "del": 0xFFFF,
    "insert": 0xFF63,
    "home": 0xFF50,
    "end": 0xFF57,
    "pageup": 0xFF55,
    "pagedown": 0xFF56,
    "prior": 0xFF55,
    "next": 0xFF56,
    "left": 0xFF51,
    "up": 0xFF52,
    "right": 0xFF53,
    "down": 0xFF54,
    "capslock": 0xFFE5,
    "numlock": 0xFF7F,
    "printscreen": 0xFF61,
    "menu": 0xFF67,
    "minus": 0x002D,
    "equal": 0x003D,
    "comma": 0x002C,
    "period": 0x002E,
    "slash": 0x002F,
    "backslash": 0x005C,
    "semicolon": 0x003B,
    "apostrophe": 0x0027,
    "grave": 0x0060,
    "bracketleft": 0x005B,
    "bracketright": 0x005D,
    "plus": 0x002B,
}
# 功能键 F1..F12 的 keysym 是连续的（0xFFBE 起）。
NAMED_KEYSYMS.update({f"f{index}": 0xFFBE + index - 1 for index in range(1, 13)})

# 控制字符走具名 keysym，否则 XTEST 会把 0x0a 当成未知键码。
_CONTROL_CHAR_KEYSYMS: dict[str, int] = {
    "\n": 0xFF0D,
    "\r": 0xFF0D,
    "\t": 0xFF09,
    "\b": 0xFF08,
    "\x1b": 0xFF1B,
    "\x7f": 0xFF08,
}

# 美式布局：需要 Shift 才打得出的符号 → 其未加 Shift 的基础字符。
_SHIFTED_BASE_CHARS: dict[str, str] = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8",
    "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";",
    '"': "'", "<": ",", ">": ".", "?": "/", "~": "`",
}


def is_modifier(token: str) -> bool:
    """token 是否是修饰键名（ctrl/shift/alt/super...）。"""
    return isinstance(token, str) and token.strip().lower() in MODIFIER_KEYSYMS


def keysym_for_token(token: str) -> int | None:
    """把单个按键 token 换成 keysym；未知名字返回 None。

    单字符 token（含大写）返回其小写 keysym —— 大写由 Shift 表达，见
    ``keysyms_for_char``/``x11.py`` 的 chord 解析。
    """
    if not isinstance(token, str):
        return None
    text = token.strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered in MODIFIER_KEYSYMS:
        return MODIFIER_KEYSYMS[lowered]
    if lowered in NAMED_KEYSYMS:
        return NAMED_KEYSYMS[lowered]
    if len(text) == 1:
        code = ord(text)
        if code >= 0x7F:
            return None
        if "A" <= text <= "Z":
            return ord(text.lower())
        return code
    return None


def keysyms_for_char(char: str) -> list[int] | None:
    """把一个字符翻译成"要按的 keysym 序列"（可能带前导 Shift）。

    返回 None 表示该字符无法用 XTEST 可靠键入（非 ASCII、C0 控制符等），
    调用方必须据此返回 UNSUPPORTED_TEXT，不允许跳过该字符。
    """
    if not isinstance(char, str) or len(char) != 1:
        return None
    if char in _CONTROL_CHAR_KEYSYMS:
        return [_CONTROL_CHAR_KEYSYMS[char]]
    if char in _SHIFTED_BASE_CHARS:
        return [SHIFT_KEYSYM, ord(_SHIFTED_BASE_CHARS[char])]
    if "A" <= char <= "Z":
        return [SHIFT_KEYSYM, ord(char.lower())]
    code = ord(char)
    if 0x20 <= code < 0x7F:
        return [code]
    return None


def chords_from(keys: Any) -> list[list[str]]:
    """把 ``arguments.keys`` 规范成 chord 列表（每个 chord 是按键 token 序列）。

    支持三种写法：
    - ``"ctrl+s"`` → ``[["ctrl", "s"]]``（单个快捷键）
    - ``["alt", "tab"]`` → ``[["alt", "tab"]]``（数组元素拼成一个 chord）
    - ``["ctrl+s", "ctrl+w"]`` → 两个 chord 依次按下（元素自带 ``+`` 时视为序列）

    结构非法时抛 ValueError（调用方转成 INVALID_ARGUMENT），不做猜测。
    """
    if isinstance(keys, str):
        tokens = _split_chord(keys)
        if not tokens:
            raise ValueError("keys string is empty")
        return [tokens]
    if isinstance(keys, (list, tuple)):
        items = list(keys)
        if not items:
            raise ValueError("keys array is empty")
        if not all(isinstance(item, str) for item in items):
            raise ValueError("keys array must contain strings only")
        if all("+" not in item for item in items):
            tokens = [item.strip() for item in items if item.strip()]
            if not tokens:
                raise ValueError("keys array is empty")
            return [tokens]
        chords: list[list[str]] = []
        for item in items:
            tokens = _split_chord(item)
            if not tokens:
                raise ValueError("keys array contains an empty chord")
            chords.append(tokens)
        return chords
    raise ValueError("keys must be a string or an array of strings")


def _split_chord(text: str) -> list[str]:
    return [part.strip() for part in text.split("+") if part.strip()]