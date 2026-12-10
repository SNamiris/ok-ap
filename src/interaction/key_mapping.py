"""任务使用逻辑键名。仅在发送时查一次映射，桌面和云游戏共用同一套键名。"""

import json
import logging
from pathlib import Path
from string import ascii_lowercase, digits
from tempfile import NamedTemporaryFile

from src.core.user_data import KEY_MAPPING_FILE

# DOM key、DOM code、Windows 虚拟键。普通修饰键与左键共用映射。
KEYS = {
    "esc": ("Escape", "Escape", 27),
    "enter": ("Enter", "Enter", 13),
    "space": (" ", "Space", 32),
    "tab": ("Tab", "Tab", 9),
    "up": ("ArrowUp", "ArrowUp", 38),
    "down": ("ArrowDown", "ArrowDown", 40),
    "left": ("ArrowLeft", "ArrowLeft", 37),
    "right": ("ArrowRight", "ArrowRight", 39),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46),
    "home": ("Home", "Home", 36),
    "end": ("End", "End", 35),
    "pageup": ("PageUp", "PageUp", 33),
    "pagedown": ("PageDown", "PageDown", 34),
    "insert": ("Insert", "Insert", 45),
    "capslock": ("CapsLock", "CapsLock", 20),
    "numlock": ("NumLock", "NumLock", 144),
    "scrolllock": ("ScrollLock", "ScrollLock", 145),
    "pause": ("Pause", "Pause", 19),
    "printscreen": ("PrintScreen", "PrintScreen", 44),
    "/": ("/", "Slash", 191),
    "`": ("`", "Backquote", 192),
    ",": (",", "Comma", 188),
    ".": (".", "Period", 190),
    "-": ("-", "Minus", 189),
    "=": ("=", "Equal", 187),
    "[": ("[", "BracketLeft", 219),
    "]": ("]", "BracketRight", 221),
    "\\": ("\\", "Backslash", 220),
    ";": (";", "Semicolon", 186),
    "'": ("'", "Quote", 222),
    "num*": ("*", "NumpadMultiply", 106),
    "num+": ("+", "NumpadAdd", 107),
    "num-": ("-", "NumpadSubtract", 109),
    "num.": (".", "NumpadDecimal", 110),
    "num/": ("/", "NumpadDivide", 111),
}
for short, name, vk in (("alt", "Alt", 18), ("ctrl", "Control", 17), ("shift", "Shift", 16)):
    KEYS[short] = name, name + "Left", vk
    KEYS["r" + short] = name, name + "Right", vk
for char in ascii_lowercase + digits:
    KEYS[char] = char, ("Digit" if char.isdigit() else "Key") + char.upper(), ord(char.upper())
for digit in digits:
    KEYS["num" + digit] = digit, "Numpad" + digit, 96 + int(digit)
for number in range(1, 25):
    KEYS[f"f{number}"] = f"F{number}", f"F{number}", 111 + number

_ALIASES = {
    "escape": "esc",
    "return": "enter",
    " ": "space",
    "control": "ctrl",
    "lcontrol": "ctrl",
    "rcontrol": "rctrl",
    "alt_gr": "ralt",
    "page_up": "pageup",
    "page_down": "pagedown",
    "caps_lock": "capslock",
    "num_lock": "numlock",
    "scroll_lock": "scrolllock",
    "print_screen": "printscreen",
}
for modifier in ("shift", "ctrl", "alt"):
    _ALIASES["l" + modifier] = _ALIASES[modifier + "_l"] = modifier
    _ALIASES[modifier + "_r"] = "r" + modifier


def normalize_key(key: str) -> str:
    name = str(key).lower()
    return _ALIASES.get(name, name)


def key_fields(key: str) -> tuple[str, str, int]:
    try:
        return KEYS[normalize_key(key)]
    except KeyError:
        raise ValueError(f"云游戏不支持此按键 {key!r}") from None


SIDE_VKS = {"shift": 160, "rshift": 161, "ctrl": 162, "rctrl": 163, "alt": 164, "ralt": 165}


class KeyMapping:
    """界面是唯一写入方。保存成功后整体替换，发键线程只读内存快照。"""

    def __init__(self, path: Path):
        self.path = path
        self._bindings: dict[str, str] = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("按键映射应为对象")
            for source, target in data.items():
                if isinstance(target, str):
                    source, target = normalize_key(source), normalize_key(target)
                    if source in KEYS and target in KEYS and source != target:
                        self._bindings[source] = target
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("无法读取按键映射 %s", path, exc_info=True)

    def resolve(self, key: str) -> str:
        source = normalize_key(key)
        return self._bindings.get(source, source)

    def bindings(self) -> dict[str, str]:
        return self._bindings.copy()

    def recording_vk(self, key: str) -> int:
        # 未改键的 Ctrl 保持原来的左右通用检测。用户明确录入的修饰键区分左右。
        target = self.resolve(key)
        return SIDE_VKS[target] if target != key and target in SIDE_VKS else KEYS[target][2]

    def save(self, bindings: dict[str, str]) -> None:
        if any(k not in KEYS or v not in KEYS or k == v for k, v in bindings.items()):
            raise ValueError("无效的按键映射")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            temp = Path(stream.name)
        try:
            temp.write_text(json.dumps(bindings, indent=2) + "\n", encoding="utf-8")
            temp.replace(self.path)
        finally:
            temp.unlink(missing_ok=True)
        self._bindings = bindings.copy()


key_mapping = KeyMapping(KEY_MAPPING_FILE)
