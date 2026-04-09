#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Online mode for momo-writer, backed by musey springboot APIs."""

from __future__ import annotations

import json
import locale
import os
import re
import shlex
import subprocess
import sys
import tempfile
from getpass import getpass
from html import escape
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib import error, request

DEFAULT_BASE_URL = os.getenv("MOMO_API_BASE_URL", "https://musey.site")
CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".momo_config")
ONLINE_STATE_FILE = os.path.join(CONFIG_DIR, "online.json")
BOOKSHELF_WINDOW_SIZE = 5


class OnlineError(RuntimeError):
    pass


class AuthError(OnlineError):
    pass


def _parse_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return None


def _json_bytes(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _count_words(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


class _HtmlToTextParser(HTMLParser):
    _BLOCK_END_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "dl",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.ignore_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self.ignore_depth += 1
            return
        if self.ignore_depth:
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            if self.parts and not self.parts[-1].endswith("\n"):
                self.parts.append("\n")
            self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self.ignore_depth = max(0, self.ignore_depth - 1)
            return
        if self.ignore_depth:
            return
        if tag in self._BLOCK_END_TAGS:
            self.parts.append("\n\n" if tag != "li" else "\n")

    def handle_data(self, data: str) -> None:
        if self.ignore_depth or not data:
            return
        self.parts.append(data)


def _html_to_terminal_text(content: str) -> str:
    if not content:
        return ""
    if "<" not in content or ">" not in content:
        return content.replace("\r\n", "\n").replace("\r", "\n").strip()

    parser = _HtmlToTextParser()
    try:
        parser.feed(content)
        parser.close()
    except Exception:
        return content.replace("\r\n", "\n").replace("\r", "\n").strip()

    text = "".join(parser.parts)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _terminal_text_to_html(content: str) -> str:
    text = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""

    paragraphs = re.split(r"\n{2,}", text)
    html_parts: List[str] = []
    for paragraph in paragraphs:
        lines = paragraph.split("\n")
        paragraph_html = "<br>".join(escape(line) for line in lines)
        html_parts.append(f"<p>{paragraph_html}</p>")
    return "".join(html_parts)


def _load_chapter_text(client: "ApiClient", book_id: int, chapter_id: int) -> Tuple[Dict[str, Any], str]:
    chapter = client.call("GET", f"/api/write/{book_id}/chapters/{chapter_id}") or {}
    return chapter, _html_to_terminal_text((chapter or {}).get("content") or "")


def _save_chapter_text(client: "ApiClient", book_id: int, chapter_id: int, content: str) -> None:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    payload = {
        "content": _terminal_text_to_html(normalized),
        "words": _count_words(normalized),
    }
    client.call("PUT", f"/api/write/{book_id}/chapters/{chapter_id}/content", payload)


def _split_text_lines(content: str) -> List[str]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    return lines if lines else [""]


def _join_text_lines(lines: List[str]) -> str:
    if not lines:
        return ""
    return "\n".join(lines)


def _fit_cursor_to_window(cursor: int, offset: int, total_lines: int, height: int) -> Tuple[int, int]:
    if total_lines <= 0:
        return 0, 0
    cursor = max(0, min(cursor, total_lines - 1))
    max_offset = max(0, total_lines - height)
    if cursor < offset:
        offset = cursor
    elif cursor >= offset + height:
        offset = cursor - height + 1
    offset = max(0, min(offset, max_offset))
    return cursor, offset


def _render_read_window_lines(
    title: str,
    lines: List[str],
    height: int,
    cursor: int,
    offset: int,
    dirty: bool,
    status: str,
) -> List[str]:
    total = max(1, len(lines))
    end = min(len(lines), offset + height)
    modified = " [modified]" if dirty else ""
    output = [
        title,
        f"Line {cursor + 1}/{total}  View {offset + 1}-{max(offset + 1, end)}/{total}{modified}",
        "Up/Down or j/k move, Enter/e edit, o insert below, d delete, Esc/q save and close.",
        "",
    ]
    for idx in range(offset, end):
        marker = ">" if idx == cursor else " "
        text = lines[idx]
        output.append(f"{marker}{idx + 1:>4} {text}")
    if end == offset:
        output.append(">   1 ")
    if status:
        output.extend(["", status])
    return output


def _prompt_edit_line(line_no: int, current_text: str, insert_mode: bool = False) -> Optional[str]:
    action = "Insert" if insert_mode else "Edit"
    try:
        from prompt_toolkit.shortcuts import prompt

        return prompt(f"{action} line {line_no}> ", default=current_text)
    except KeyboardInterrupt:
        print("Canceled.")
        return None
    except EOFError:
        return None
    except Exception:
        print(f"{action} line {line_no}. Current text: {current_text}")
        try:
            return input(f"{action} line {line_no}> ")
        except EOFError:
            return None


def _show_text_window(title: str, content: str, height: int = 5, start_at_top: bool = False) -> None:
    lines = content.splitlines()
    height = max(1, int(height))
    offset = 0 if start_at_top else max(0, len(lines) - height)

    try:
        from prompt_toolkit.application import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.styles import Style

        def render() -> str:
            window = lines[offset:offset + height]
            if not window:
                window = [""]
            return f"{title}\n\n" + "\n".join(window) + "\n\nUp/Down to scroll, Esc to close."

        control = FormattedTextControl(text=render)
        kb = KeyBindings()

        @kb.add("up")
        def _up(event):
            nonlocal offset
            if offset > 0:
                offset -= 1
                event.app.invalidate()

        @kb.add("down")
        def _down(event):
            nonlocal offset
            if offset + height < len(lines):
                offset += 1
                event.app.invalidate()

        @kb.add("escape")
        @kb.add("q")
        def _close(event):
            event.app.exit()

        style = Style.from_dict({"": "bg:#1c1c1c #d0d0d0"})
        app = Application(
            layout=Layout(Window(control, height=height + 4, wrap_lines=True)),
            key_bindings=kb,
            full_screen=False,
            style=style,
        )
        app.run()
        _clear_terminal()
        return
    except Exception:
        pass

    window = lines[offset:offset + height]
    if not window:
        window = [""]
    print(title)
    print()
    print("\n".join(window))
    try:
        input("\nPress Enter to close preview...")
    except EOFError:
        pass
    _clear_terminal()


def _run_read_window_prompt_toolkit(
    title: str,
    lines: List[str],
    height: int,
    cursor: int,
    offset: int,
    dirty: bool,
    status: str,
) -> Optional[Tuple[str, int, int]]:
    try:
        from prompt_toolkit.application import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout
        from prompt_toolkit.layout.containers import Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.styles import Style

        cursor, offset = _fit_cursor_to_window(cursor, offset, len(lines), height)

        def render():
            fragments: List[Tuple[str, str]] = []
            rendered = _render_read_window_lines(title, lines, height, cursor, offset, dirty, status)
            for row, text in enumerate(rendered):
                style = ""
                if row == 0:
                    style = "class:title"
                elif row in (1, 2):
                    style = "class:hint"
                elif row >= 4 and (row - 4 + offset) < len(lines):
                    idx = row - 4 + offset
                    style = "class:current" if idx == cursor else ""
                fragments.append((style, text))
                fragments.append(("", "\n"))
            return fragments

        control = FormattedTextControl(text=render)
        kb = KeyBindings()

        @kb.add("up")
        @kb.add("k")
        def _up(event):
            nonlocal cursor, offset
            cursor, offset = _fit_cursor_to_window(cursor - 1, offset, len(lines), height)
            event.app.invalidate()

        @kb.add("down")
        @kb.add("j")
        def _down(event):
            nonlocal cursor, offset
            cursor, offset = _fit_cursor_to_window(cursor + 1, offset, len(lines), height)
            event.app.invalidate()

        @kb.add("pageup")
        def _page_up(event):
            nonlocal cursor, offset
            cursor, offset = _fit_cursor_to_window(cursor - height, offset, len(lines), height)
            event.app.invalidate()

        @kb.add("pagedown")
        def _page_down(event):
            nonlocal cursor, offset
            cursor, offset = _fit_cursor_to_window(cursor + height, offset, len(lines), height)
            event.app.invalidate()

        @kb.add("enter")
        @kb.add("e")
        def _edit(event):
            event.app.exit(result=("edit", cursor, offset))

        @kb.add("o")
        def _insert(event):
            event.app.exit(result=("insert", cursor, offset))

        @kb.add("d")
        def _delete(event):
            event.app.exit(result=("delete", cursor, offset))

        @kb.add("escape")
        @kb.add("q")
        def _close(event):
            event.app.exit(result=("close", cursor, offset))

        style = Style.from_dict({
            "": "bg:#1c1c1c #d0d0d0",
            "title": "bold",
            "hint": "#9f9f9f",
            "current": "bg:#3c3c3c #ffffff",
        })
        app = Application(
            layout=Layout(Window(control, height=height + 6, wrap_lines=True)),
            key_bindings=kb,
            full_screen=False,
            style=style,
        )
        result = app.run()
        _clear_terminal()
        return result
    except Exception:
        return None


def _run_read_window_msvcrt(
    title: str,
    lines: List[str],
    height: int,
    cursor: int,
    offset: int,
    dirty: bool,
    status: str,
) -> Optional[Tuple[str, int, int]]:
    if os.name != "nt":
        return None
    try:
        import msvcrt
    except Exception:
        return None

    cursor, offset = _fit_cursor_to_window(cursor, offset, len(lines), height)
    while True:
        _clear_terminal()
        for line in _render_read_window_lines(title, lines, height, cursor, offset, dirty, status):
            print(line)
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):
            key2 = msvcrt.getwch()
            if key2 == "H":
                cursor, offset = _fit_cursor_to_window(cursor - 1, offset, len(lines), height)
            elif key2 == "P":
                cursor, offset = _fit_cursor_to_window(cursor + 1, offset, len(lines), height)
            elif key2 == "I":
                cursor, offset = _fit_cursor_to_window(cursor - height, offset, len(lines), height)
            elif key2 == "Q":
                cursor, offset = _fit_cursor_to_window(cursor + height, offset, len(lines), height)
            continue
        lowered = key.lower()
        if key == "\r" or lowered == "e":
            return "edit", cursor, offset
        if lowered == "o":
            return "insert", cursor, offset
        if lowered == "d":
            return "delete", cursor, offset
        if key == "\x1b" or lowered == "q":
            _clear_terminal()
            return "close", cursor, offset
        if lowered == "k":
            cursor, offset = _fit_cursor_to_window(cursor - 1, offset, len(lines), height)
        elif lowered == "j":
            cursor, offset = _fit_cursor_to_window(cursor + 1, offset, len(lines), height)


def _run_read_window_plain_input(
    title: str,
    lines: List[str],
    height: int,
    cursor: int,
    offset: int,
    dirty: bool,
    status: str,
) -> Tuple[str, int, int]:
    while True:
        cursor, offset = _fit_cursor_to_window(cursor, offset, len(lines), height)
        _clear_terminal()
        for line in _render_read_window_lines(title, lines, height, cursor, offset, dirty, status):
            print(line)
        try:
            raw = input("read> ").strip().lower()
        except EOFError:
            _clear_terminal()
            return "close", cursor, offset
        if raw in ("q", "quit", "exit"):
            _clear_terminal()
            return "close", cursor, offset
        if raw in ("e", "edit", ""):
            return "edit", cursor, offset
        if raw in ("o", "open", "insert"):
            return "insert", cursor, offset
        if raw in ("d", "del", "delete"):
            return "delete", cursor, offset
        if raw in ("k", "up", "u"):
            cursor -= 1
            continue
        if raw in ("j", "down", "n"):
            cursor += 1
            continue
        if raw in ("pgup", "pageup"):
            cursor -= height
            continue
        if raw in ("pgdn", "pagedown"):
            cursor += height
            continue
        if raw.isdigit():
            cursor = int(raw) - 1
            continue


def _read_edit_text_window(title: str, content: str, height: int = 5, start_at_top: bool = True) -> str:
    lines = _split_text_lines(content)
    height = max(1, int(height))
    cursor = 0 if start_at_top else max(0, len(lines) - 1)
    offset = 0 if start_at_top else max(0, len(lines) - height)
    dirty = False
    status = "Use e/Enter to edit the current line."

    while True:
        result = _run_read_window_prompt_toolkit(title, lines, height, cursor, offset, dirty, status)
        if result is None:
            result = _run_read_window_msvcrt(title, lines, height, cursor, offset, dirty, status)
        if result is None:
            result = _run_read_window_plain_input(title, lines, height, cursor, offset, dirty, status)

        action, cursor, offset = result
        cursor, offset = _fit_cursor_to_window(cursor, offset, len(lines), height)

        if action == "close":
            return _join_text_lines(lines)

        if action == "edit":
            edited = _prompt_edit_line(cursor + 1, lines[cursor], insert_mode=False)
            _clear_terminal()
            if edited is None:
                status = "Edit canceled."
                continue
            if edited != lines[cursor]:
                lines[cursor] = edited
                dirty = True
                status = f"Line {cursor + 1} updated."
            else:
                status = f"Line {cursor + 1} unchanged."
            continue

        if action == "insert":
            insert_at = min(len(lines), cursor + 1)
            lines.insert(insert_at, "")
            cursor = insert_at
            cursor, offset = _fit_cursor_to_window(cursor, offset, len(lines), height)
            edited = _prompt_edit_line(cursor + 1, "", insert_mode=True)
            _clear_terminal()
            if edited is None:
                del lines[insert_at]
                if not lines:
                    lines.append("")
                cursor, offset = _fit_cursor_to_window(max(0, cursor - 1), offset, len(lines), height)
                status = "Insert canceled."
                continue
            lines[cursor] = edited
            dirty = True
            status = f"Inserted line {cursor + 1}."
            continue

        if action == "delete":
            removed = cursor + 1
            if len(lines) == 1:
                lines[0] = ""
            else:
                del lines[cursor]
            dirty = True
            cursor, offset = _fit_cursor_to_window(cursor, offset, len(lines), height)
            status = f"Deleted line {removed}."


def _clear_terminal() -> None:
    try:
        os.system("cls" if os.name == "nt" else "clear")
    except Exception:
        pass


def _normalize_shell_command(cmd: str, command_names: Iterable[str]) -> str:
    cmd = cmd.strip()
    if not cmd or cmd.startswith("/") or cmd.startswith("__"):
        return cmd
    parts = cmd.split(maxsplit=1)
    head = parts[0]
    if head not in command_names:
        return cmd
    if len(parts) == 1:
        return f"/{head}"
    return f"/{head} {parts[1]}"


def _copy_text_to_clipboard(text: str) -> Tuple[bool, Optional[str]]:
    try:
        if sys.platform == "win32":
            subprocess.run(["clip"], input=text, text=True, check=True)
            return True, None
        if sys.platform == "darwin":
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
            return True, None
        for command in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            try:
                subprocess.run(command, input=text.encode("utf-8"), check=True)
                return True, None
            except FileNotFoundError:
                continue
        return False, "No clipboard command available (xclip/xsel)."
    except Exception as exc:
        return False, str(exc)


def _default_editor() -> str:
    editor = os.getenv("EDITOR")
    if editor:
        return editor
    return "notepad" if os.name == "nt" else "vi"


def _open_external_editor(content: str, chapter_title: str, editor: Optional[str]) -> str:
    safe_title = "".join("_" if c in '<>:"/\\|?*' else c for c in chapter_title).strip() or "chapter"
    with tempfile.TemporaryDirectory(prefix="momo-online-") as tmp:
        path = os.path.join(tmp, f"{safe_title}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

        command = editor or _default_editor()
        cmd = shlex.split(command, posix=(os.name != "nt")) + [path]
        subprocess.run(cmd, check=True)

        with open(path, "r", encoding="utf-8") as f:
            return f.read()


def _prompt_text(label: str, required: bool = True, default: Optional[str] = None) -> str:
    while True:
        tip = f" [{default}]" if default else ""
        value = input(f"{label}{tip}: ").strip()
        if value:
            return value
        if default is not None:
            return default
        if not required:
            return ""
        print("Input required.")


def _prompt_multiline(label: str) -> str:
    print(f"{label} (.end on single line to finish)")
    lines: List[str] = []
    while True:
        line = input()
        if line == ".end":
            break
        lines.append(line)
    return "\n".join(lines)


def _prompt_yes_no(label: str, default_no: bool = True) -> bool:
    default = "N" if default_no else "Y"
    answer = input(f"{label} (y/{default}): ").strip().lower()
    if not answer:
        return not default_no
    return answer == "y"


def _parse_window_args(args: List[str], default_height: int, default_start_at_top: bool) -> Tuple[int, bool]:
    height = max(1, int(default_height))
    start_at_top = default_start_at_top
    top_words = {"top", "start", "head", "begin", "first", "上", "开头", "顶部", "最前", "头"}
    bottom_words = {"bottom", "end", "tail", "last", "下", "末尾", "结尾", "底部", "最后"}

    for arg in args:
        token = str(arg).strip().lower()
        if not token:
            continue
        if token.isdigit():
            height = max(1, int(token))
            continue
        if token in top_words:
            start_at_top = True
            continue
        if token in bottom_words:
            start_at_top = False
            continue
        raise ValueError(f"Unknown window argument: {arg}")
    return height, start_at_top


def _default_help_language() -> str:
    candidates: List[str] = []
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.getenv(key)
        if value:
            candidates.append(value)
    try:
        default_locale = locale.getdefaultlocale()[0]
        if default_locale:
            candidates.append(default_locale)
    except Exception:
        pass

    for value in candidates:
        if str(value).lower().startswith("zh"):
            return "zh"
    return "en"


def _normalize_help_language(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    token = str(value).strip().lower()
    if not token:
        return None
    if token in {"zh", "zh-cn", "zh-hans", "cn", "chinese", "中文", "汉语", "简中", "简体"}:
        return "zh"
    if token in {"en", "en-us", "english", "英文", "英语"}:
        return "en"
    return None


def _toggle_help_language(language: str) -> str:
    return "en" if language == "zh" else "zh"


def _build_chapter_help_text(language: str) -> Tuple[str, str]:
    language = _normalize_help_language(language) or _default_help_language()
    if language == "zh":
        lines = [
            "章节帮助",
            "",
            "语言切换",
            "  /help                  用当前帮助语言打开帮助。",
            "  /help zh               切换到中文帮助并打开。",
            "  /help en               切换到英文帮助并打开。",
            "  /help toggle           在中英文之间切换并打开。",
            "",
            "基础命令",
            "  /back                  返回目录。",
            "  /q                     退出 online 模式。",
            "  /clear                 清空终端输出。",
            "  /copy                  复制当前章节全文。",
            "  /title <标题>          修改当前章节标题。",
            "  /del                   删除当前章节。",
            "",
            "写作模式",
            "  /w                     逐行写作模式。",
            "                         你每输入一行，就会追加并自动保存。",
            "                         单独输入 exit 结束写作。",
            "",
            "只读预览",
            "  /show [N] [top|bottom]",
            "                         打开只读预览窗口。",
            "                         N 表示窗口高度，默认 5。",
            "                         默认从末尾开始看。",
            "                         top/start/head 和 bottom/end/tail 都能识别。",
            "  示例：",
            "    /show",
            "    /show top",
            "    /show 10 top",
            "    /show bottom 15",
            "",
            "阅读编辑窗口",
            "  /r [N] [top|bottom]",
            "                         打开可阅读、可改行的编辑窗口。",
            "                         N 表示窗口高度，默认 5。",
            "                         默认从开头开始看。",
            "                         top/start/head 和 bottom/end/tail 都能识别。",
            "  示例：",
            "    /r",
            "    /r end",
            "    /r 15 bottom",
            "    /r top 12",
            "",
            "阅读窗口按键",
            "  Up/Down 或 j/k         移动当前行。",
            "  PageUp/PageDown        按一整窗跳转。",
            "  Enter 或 e             编辑当前行。",
            "  o                      在当前行下面插入新行。",
            "  d                      删除当前行。",
            "  Esc 或 q               保存修改并关闭窗口。",
            "",
            "其他编辑方式",
            "  /save                  用多行输入整体覆盖当前章节。",
            "                         单独输入 .end 结束输入。",
            "  /edit [editor]         打开外部编辑器。",
            "                         示例：/edit \"code --wait\"",
            "",
            "提示",
            "  1. 参数顺序可以交换，例如 /r 15 bottom 和 /r bottom 15 都可以。",
            "  2. /show 只读，/r 是边读边改。",
            "  3. /r 里长行会自动折行显示，但保存时仍然算作原来的一行。",
            "  4. 语言偏好会保存在 ~/.momo_config/online.json 里。",
            "  5. 在支持 prompt_toolkit 的终端里，输入 /help、/show、/r 后会出现参数补全和底部提示。",
        ]
        return "章节帮助", "\n".join(lines)

    lines = [
        "Chapter Shell Help",
        "",
        "Language",
        "  /help                  Open help in the current help language.",
        "  /help zh               Switch help to Chinese and open it.",
        "  /help en               Switch help to English and open it.",
        "  /help toggle           Toggle help language and open it.",
        "",
        "Basics",
        "  /back                  Return to catalog.",
        "  /q                     Exit online mode.",
        "  /clear                 Clear terminal output.",
        "  /copy                  Copy the whole chapter.",
        "  /title <name>          Rename the current chapter.",
        "  /del                   Delete the current chapter.",
        "",
        "Writing",
        "  /w                     Line-by-line writing mode.",
        "                         Each input line is appended and auto-saved.",
        "                         Type exit on a single line to stop.",
        "",
        "Read-Only Preview",
        "  /show [N] [top|bottom]",
        "                         Show a read-only preview window.",
        "                         N = visible height, default is 5.",
        "                         Default position is bottom.",
        "                         top/start/head and bottom/end/tail all work.",
        "  Examples:",
        "    /show",
        "    /show top",
        "    /show 10 top",
        "    /show bottom 15",
        "",
        "Read And Edit Window",
        "  /r [N] [top|bottom]",
        "                         Open the line editor window.",
        "                         N = visible height, default is 5.",
        "                         Default position is top.",
        "                         top/start/head and bottom/end/tail all work.",
        "  Examples:",
        "    /r",
        "    /r end",
        "    /r 15 bottom",
        "    /r top 12",
        "",
        "Read Window Keys",
        "  Up/Down or j/k         Move current line.",
        "  PageUp/PageDown        Jump by one window.",
        "  Enter or e             Edit the current line.",
        "  o                      Insert a new line below current line.",
        "  d                      Delete the current line.",
        "  Esc or q               Save changes and close the window.",
        "",
        "Other Editing Options",
        "  /save                  Replace whole chapter with multi-line input.",
        "                         Finish input with .end on a single line.",
        "  /edit [editor]         Open external editor.",
        "                         Example: /edit \"code --wait\"",
        "",
        "Tips",
        "  1. Argument order is flexible: /r 15 bottom and /r bottom 15 both work.",
        "  2. /show is for reading only. /r is for reading plus editing.",
        "  3. In /r, long lines are wrapped for display but still saved as one line.",
        "  4. Help language preference is saved in ~/.momo_config/online.json.",
        "  5. In prompt_toolkit terminals, /help, /show, and /r show argument completions and a live hint bar.",
    ]
    return "Chapter Help", "\n".join(lines)


def _build_chapter_command_prompt_data(language: str) -> Tuple[Dict[str, str], List[Tuple[str, str]], Dict[str, str], str]:
    language = _normalize_help_language(language) or _default_help_language()
    if language == "zh":
        command_hints = {
            "/w": "逐行写作并自动保存",
            "/show": "只读预览，可加 N 和 top/bottom",
            "/r": "阅读编辑，可加 N 和 top/bottom",
            "/help": "帮助，可加 zh/en/toggle",
            "/copy": "复制当前章节全文",
            "/save": "多行整体覆盖当前章节",
            "/edit": "打开外部编辑器，可指定 editor",
            "/title": "修改章节标题",
            "/del": "删除当前章节",
            "/clear": "清空终端",
            "/back": "返回目录",
            "/q": "退出 online 模式",
        }
        command_completions = [
            ("/help", "打开当前帮助语言"),
            ("/help zh", "切到中文帮助"),
            ("/help en", "切到英文帮助"),
            ("/help toggle", "中英文切换"),
            ("/show", "默认从末尾只读预览"),
            ("/show top", "从开头预览"),
            ("/show bottom", "从末尾预览"),
            ("/show 10 top", "10 行窗口，从开头预览"),
            ("/show 15 bottom", "15 行窗口，从末尾预览"),
            ("/r", "默认从开头进入阅读编辑"),
            ("/r end", "直接定位到末尾"),
            ("/r top", "从开头进入阅读编辑"),
            ("/r 12 top", "12 行窗口，从开头进入"),
            ("/r 15 bottom", "15 行窗口，直接到末尾"),
            ("/edit", "使用默认编辑器"),
            ("/edit \"code --wait\"", "用 VS Code 打开"),
            ("/edit notepad", "用 notepad 打开"),
            ("/title ", "修改章节标题"),
            ("/w", "逐行写作"),
            ("/save", "整体覆盖章节"),
            ("/copy", "复制全文"),
            ("/del", "删除章节"),
            ("/back", "返回目录"),
            ("/q", "退出"),
        ]
        usage_hints = {
            "/help": "帮助: /help | /help zh | /help en | /help toggle",
            "/show": "用法: /show [N] [top|bottom]  例: /show top  /show 10 bottom",
            "/r": "用法: /r [N] [top|bottom]  例: /r end  /r 15 bottom",
            "/edit": "用法: /edit [editor]  例: /edit \"code --wait\"",
            "/title": "用法: /title <新标题>",
            "/save": "整体覆盖模式，结束输入请单独输入 .end",
            "/w": "逐行写作模式，结束输入请单独输入 exit",
        }
        default_toolbar = "Tab 补全命令；输入 /show 或 /r 后按空格，可以继续看到可选参数示例。"
        return command_hints, command_completions, usage_hints, default_toolbar

    command_hints = {
        "/w": "line-by-line writing with auto-save",
        "/show": "read-only preview with optional N and top/bottom",
        "/r": "read/edit window with optional N and top/bottom",
        "/help": "help with optional zh/en/toggle",
        "/copy": "copy the whole chapter",
        "/save": "replace whole chapter with multi-line input",
        "/edit": "open external editor, optional editor arg",
        "/title": "rename the chapter",
        "/del": "delete the chapter",
        "/clear": "clear terminal output",
        "/back": "return to catalog",
        "/q": "exit online mode",
    }
    command_completions = [
        ("/help", "open help in current language"),
        ("/help zh", "switch help to Chinese"),
        ("/help en", "switch help to English"),
        ("/help toggle", "toggle help language"),
        ("/show", "read-only preview from bottom"),
        ("/show top", "preview from the start"),
        ("/show bottom", "preview from the end"),
        ("/show 10 top", "10-line preview from start"),
        ("/show 15 bottom", "15-line preview from end"),
        ("/r", "open read/edit window from top"),
        ("/r end", "jump straight to the end"),
        ("/r top", "open read/edit window from top"),
        ("/r 12 top", "12-line window from top"),
        ("/r 15 bottom", "15-line window from end"),
        ("/edit", "use default editor"),
        ("/edit \"code --wait\"", "open in VS Code"),
        ("/edit notepad", "open in notepad"),
        ("/title ", "rename current chapter"),
        ("/w", "line-by-line writing"),
        ("/save", "replace whole chapter"),
        ("/copy", "copy whole chapter"),
        ("/del", "delete chapter"),
        ("/back", "return to catalog"),
        ("/q", "exit"),
    ]
    usage_hints = {
        "/help": "Help: /help | /help zh | /help en | /help toggle",
        "/show": "Usage: /show [N] [top|bottom]  Examples: /show top  /show 10 bottom",
        "/r": "Usage: /r [N] [top|bottom]  Examples: /r end  /r 15 bottom",
        "/edit": "Usage: /edit [editor]  Example: /edit \"code --wait\"",
        "/title": "Usage: /title <new title>",
        "/save": "Replace whole chapter mode. Finish with .end on its own line.",
        "/w": "Line-by-line writing mode. Type exit on its own line to stop.",
    }
    default_toolbar = "Press Tab to complete commands. After /show or /r plus a space, optional argument examples will appear."
    return command_hints, command_completions, usage_hints, default_toolbar


def _read_shell_command_nav(
    prompt_text: str,
    command_hints: Dict[str, str],
    command_completions: Optional[List[Tuple[str, str]]] = None,
    usage_hints: Optional[Dict[str, str]] = None,
    default_toolbar: str = "",
    enable_left_back: bool = False,
    enable_right_cat: bool = False,
) -> str:
    try:
        from prompt_toolkit.application.current import get_app
        from prompt_toolkit.completion import Completer, Completion
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.shortcuts import prompt

        completion_entries = command_completions or list(command_hints.items())
        usage_hints = usage_hints or {}

        class SlashCompleter(Completer):
            def get_completions(self, document, complete_event):
                text = document.text_before_cursor.lstrip()
                for command, meta in completion_entries:
                    if command.startswith(text):
                        yield Completion(command, start_position=-len(text), display_meta=meta)

        def _toolbar_text() -> str:
            text = get_app().current_buffer.text.strip()
            if not text:
                return default_toolbar
            for command in sorted(usage_hints.keys(), key=len, reverse=True):
                if text == command or text.startswith(command + " "):
                    return usage_hints[command]
            if text == "/":
                commands = " ".join(command_hints.keys())
                return f"Commands: {commands}"
            return default_toolbar

        quick_nav = Condition(lambda: not get_app().current_buffer.text.strip())
        kb = KeyBindings()

        if enable_right_cat:
            @kb.add("right", filter=quick_nav)
            def _right(event):
                event.app.exit(result="/cat")

        if enable_left_back:
            @kb.add("left", filter=quick_nav)
            def _left(event):
                event.app.exit(result="__back__")

        return prompt(
            prompt_text,
            completer=SlashCompleter(),
            complete_while_typing=True,
            bottom_toolbar=_toolbar_text,
            key_bindings=kb,
        )
    except Exception:
        return input(prompt_text)


def _load_online_state() -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "base_url": DEFAULT_BASE_URL,
        "token": "",
        "email": "",
        "author_name": "",
        "active_book_id": None,
        "help_language": _default_help_language(),
    }
    if not os.path.exists(ONLINE_STATE_FILE):
        return state
    try:
        with open(ONLINE_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            state.update(data)
    except Exception:
        pass
    state["help_language"] = _normalize_help_language(state.get("help_language")) or _default_help_language()
    return state


def _save_online_state(state: Dict[str, Any]) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(ONLINE_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


class ApiClient:
    def __init__(self, base_url: str, token: Optional[str]) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token or ""

    def call(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        need_auth: bool = True,
    ) -> Any:
        if need_auth and not self.token:
            raise AuthError("Not logged in. Please login first.")

        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
        }
        if need_auth and self.token:
            headers["Authorization"] = self.token

        req = request.Request(
            url=url,
            data=_json_bytes(payload) if payload is not None else None,
            headers=headers,
            method=method,
        )

        try:
            with request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            if exc.code == 401:
                raise AuthError("Unauthorized (token expired or invalid).") from exc
            parsed = _parse_json(raw)
            if isinstance(parsed, dict) and parsed.get("msg"):
                raise OnlineError(f"HTTP {exc.code}: {parsed.get('msg')}") from exc
            raise OnlineError(f"HTTP {exc.code}: {exc.reason}") from exc
        except error.URLError as exc:
            raise OnlineError(f"Connection failed: {url}, reason: {exc.reason}") from exc

        parsed = _parse_json(raw)
        if not isinstance(parsed, dict):
            snippet = raw[:200].replace("\n", " ")
            raise OnlineError(f"Invalid JSON response: {snippet}")

        if "status" in parsed:
            if parsed.get("status") != 0:
                raise OnlineError(parsed.get("msg") or "API request failed.")
            return parsed.get("data")
        return parsed


def _login_flow(state: Dict[str, Any]) -> None:
    base_url = state.get("base_url") or DEFAULT_BASE_URL
    email = _prompt_text("Email", required=True, default=state.get("email") or None)
    password = getpass("Password: ")
    client = ApiClient(base_url, "")
    token = client.call(
        "POST",
        "/api/user/login",
        {"email": email, "password": password},
        need_auth=False,
    )
    if not isinstance(token, str) or not token:
        raise OnlineError("Login succeeded but token is empty.")
    state["email"] = email
    state["token"] = token
    if not state.get("author_name"):
        state["author_name"] = email.split("@")[0] if "@" in email else email
    _save_online_state(state)
    print("Login success.")


def _bookshelf_window_bounds(total: int, selected: int, window_size: int = BOOKSHELF_WINDOW_SIZE) -> Tuple[int, int]:
    if total <= 0:
        return 0, 0
    if total <= window_size:
        return 0, total
    start = max(0, selected - (window_size // 2))
    max_start = total - window_size
    if start > max_start:
        start = max_start
    end = min(total, start + window_size)
    return start, end


def _select_bookshelf_prompt_toolkit(
    books: List[Dict[str, Any]],
    active_book_id: Optional[int],
    base_url: str,
    email: str,
) -> Tuple[str, Optional[int]]:
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    selected = 0
    if active_book_id is not None:
        for idx, book in enumerate(books):
            if int(book.get("id") or 0) == int(active_book_id):
                selected = idx
                break

    def render():
        lines = [
            "Momo Online - Bookshelf",
            f"Server: {base_url}",
            f"User: {email or '(unknown)'}",
            "Keys: ↑↓ select, Enter/→ open, ←/Esc/q exit, n new book, l relogin, r refresh",
            "",
        ]
        if not books:
            lines.append("(No books. Press n to create one.)")
        for idx, book in enumerate(books):
            prefix = "> " if idx == selected else "  "
            title = str(book.get("title") or "(untitled)")
            bid = book.get("id")
            chapters = int(book.get("totalChapters") or 0)
            words = int(book.get("totalWords") or 0)
            lines.append(f"{prefix}{title}")
            lines.append(f"   ID:{bid}  chapters:{chapters}  words:{words}")
        return "\n".join(lines)

    control = FormattedTextControl(text=render)
    kb = KeyBindings()

    @kb.add("up")
    def _up(event):
        nonlocal selected
        if selected > 0:
            selected -= 1
            event.app.invalidate()

    @kb.add("down")
    def _down(event):
        nonlocal selected
        if selected < len(books) - 1:
            selected += 1
            event.app.invalidate()

    @kb.add("enter")
    @kb.add("right")
    def _open(event):
        if books:
            event.app.exit(result=("open", selected))
        else:
            event.app.exit(result=("new", None))

    @kb.add("left")
    @kb.add("escape")
    @kb.add("q")
    def _exit(event):
        event.app.exit(result=("exit", None))

    @kb.add("n")
    def _new(event):
        event.app.exit(result=("new", None))

    @kb.add("l")
    def _login(event):
        event.app.exit(result=("login", None))

    @kb.add("r")
    def _refresh(event):
        event.app.exit(result=("refresh", None))

    style = Style.from_dict({"": "bg:#1c1c1c #d0d0d0"})
    app = Application(layout=Layout(Window(control)), key_bindings=kb, full_screen=False, style=style)
    return app.run()


def _bookshelf_lines(
    books: List[Dict[str, Any]],
    selected: int,
    base_url: str,
    email: str,
) -> List[str]:
    lines = [
        "Momo Online - Bookshelf",
        f"Server: {base_url}",
        f"User: {email or '(unknown)'}",
        "Keys: ↑↓ select, Enter/→ open, ←/Esc/q exit, n new book, l relogin, r refresh",
        "",
    ]
    if not books:
        lines.append("(No books. Press n to create one.)")
        return lines
    for idx, book in enumerate(books):
        prefix = "> " if idx == selected else "  "
        title = str(book.get("title") or "(untitled)")
        bid = book.get("id")
        chapters = int(book.get("totalChapters") or 0)
        words = int(book.get("totalWords") or 0)
        lines.append(f"{prefix}{title}")
        lines.append(f"   ID:{bid}  chapters:{chapters}  words:{words}")
    return lines


def _select_bookshelf_windows(
    books: List[Dict[str, Any]],
    active_book_id: Optional[int],
    base_url: str,
    email: str,
) -> Tuple[str, Optional[int]]:
    import msvcrt

    selected = 0
    if active_book_id is not None:
        for idx, book in enumerate(books):
            if int(book.get("id") or 0) == int(active_book_id):
                selected = idx
                break

    while True:
        _clear_terminal()
        print("\n".join(_bookshelf_lines(books, selected, base_url, email)))
        key = msvcrt.getwch()

        if key in ("\x00", "\xe0"):
            key2 = msvcrt.getwch()
            if key2 == "H":  # up
                if selected > 0:
                    selected -= 1
            elif key2 == "P":  # down
                if selected < len(books) - 1:
                    selected += 1
            elif key2 == "M":  # right
                if books:
                    return "open", selected
                return "new", None
            elif key2 == "K":  # left
                return "exit", None
            continue

        if key == "\r":  # enter
            if books:
                return "open", selected
            return "new", None
        if key == "\x1b":  # esc
            return "exit", None
        low = key.lower()
        if low == "q":
            return "exit", None
        if low == "n":
            return "new", None
        if low == "l":
            return "login", None
        if low == "r":
            return "refresh", None


def _bookshelf_lines_windowed(
    books: List[Dict[str, Any]],
    selected: int,
    base_url: str,
    email: str,
) -> List[str]:
    lines = [
        "Momo Online - Bookshelf",
        f"Server: {base_url}",
        f"User: {email or '(unknown)'}",
        "Keys: Up/Down select, Enter/Right open, Left/Esc/q exit, n new book, l relogin, r refresh",
        "",
    ]
    if not books:
        lines.append("(No books. Press n to create one.)")
        return lines

    start, end = _bookshelf_window_bounds(len(books), selected)
    lines.append(f"Showing {start + 1}-{end} / {len(books)}")
    lines.append("")

    for idx in range(start, end):
        book = books[idx]
        prefix = "> " if idx == selected else "  "
        title = str(book.get("title") or "(untitled)")
        bid = book.get("id")
        chapters = int(book.get("totalChapters") or 0)
        words = int(book.get("totalWords") or 0)
        lines.append(f"{prefix}{title}")
        lines.append(f"   ID:{bid}  chapters:{chapters}  words:{words}")
    return lines


def _select_bookshelf_prompt_toolkit_windowed(
    books: List[Dict[str, Any]],
    active_book_id: Optional[int],
    base_url: str,
    email: str,
) -> Tuple[str, Optional[int]]:
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    selected = 0
    if active_book_id is not None:
        for idx, book in enumerate(books):
            if int(book.get("id") or 0) == int(active_book_id):
                selected = idx
                break

    def render() -> str:
        return "\n".join(_bookshelf_lines_windowed(books, selected, base_url, email))

    control = FormattedTextControl(text=render)
    kb = KeyBindings()

    @kb.add("up")
    def _up(event):
        nonlocal selected
        if selected > 0:
            selected -= 1
            event.app.invalidate()

    @kb.add("down")
    def _down(event):
        nonlocal selected
        if selected < len(books) - 1:
            selected += 1
            event.app.invalidate()

    @kb.add("enter")
    @kb.add("right")
    def _open(event):
        if books:
            event.app.exit(result=("open", selected))
        else:
            event.app.exit(result=("new", None))

    @kb.add("left")
    @kb.add("escape")
    @kb.add("q")
    def _exit(event):
        event.app.exit(result=("exit", None))

    @kb.add("n")
    def _new(event):
        event.app.exit(result=("new", None))

    @kb.add("l")
    def _login(event):
        event.app.exit(result=("login", None))

    @kb.add("r")
    def _refresh(event):
        event.app.exit(result=("refresh", None))

    style = Style.from_dict({"": "bg:#1c1c1c #d0d0d0"})
    app = Application(layout=Layout(Window(control)), key_bindings=kb, full_screen=False, style=style)
    return app.run()


def _select_bookshelf_windows_windowed(
    books: List[Dict[str, Any]],
    active_book_id: Optional[int],
    base_url: str,
    email: str,
) -> Tuple[str, Optional[int]]:
    import msvcrt

    selected = 0
    if active_book_id is not None:
        for idx, book in enumerate(books):
            if int(book.get("id") or 0) == int(active_book_id):
                selected = idx
                break

    while True:
        _clear_terminal()
        print("\n".join(_bookshelf_lines_windowed(books, selected, base_url, email)))
        key = msvcrt.getwch()

        if key in ("\x00", "\xe0"):
            key2 = msvcrt.getwch()
            if key2 == "H":
                if selected > 0:
                    selected -= 1
            elif key2 == "P":
                if selected < len(books) - 1:
                    selected += 1
            elif key2 == "M":
                if books:
                    return "open", selected
                return "new", None
            elif key2 == "K":
                return "exit", None
            continue

        if key == "\r":
            if books:
                return "open", selected
            return "new", None
        if key == "\x1b":
            return "exit", None
        low = key.lower()
        if low == "q":
            return "exit", None
        if low == "n":
            return "new", None
        if low == "l":
            return "login", None
        if low == "r":
            return "refresh", None


def _select_bookshelf(
    books: List[Dict[str, Any]],
    active_book_id: Optional[int],
    base_url: str,
    email: str,
) -> Tuple[str, Optional[int]]:
    try:
        return _select_bookshelf_prompt_toolkit_windowed(books, active_book_id, base_url, email)
    except Exception:
        if os.name == "nt" and sys.stdin.isatty() and sys.stdout.isatty():
            try:
                return _select_bookshelf_windows_windowed(books, active_book_id, base_url, email)
            except Exception:
                pass
        print("Bookshelf:")
        for idx, book in enumerate(books, 1):
            print(f"{idx:02d}. {book.get('title')} (ID={book.get('id')})")
        raw = input("Input index to open, n new, l login, r refresh, q exit: ").strip().lower()
        if raw in ("", "q", "exit"):
            return "exit", None
        if raw == "n":
            return "new", None
        if raw == "l":
            return "login", None
        if raw == "r":
            return "refresh", None
        if raw.isdigit():
            i = int(raw) - 1
            if 0 <= i < len(books):
                return "open", i
        return "refresh", None


def _select_chapter_prompt_toolkit(book_title: str, chapters: List[Dict[str, Any]]) -> Tuple[str, Optional[int]]:
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    selected = 0

    def render():
        lines = [
            f"Catalog - {book_title}",
            "Keys: ↑↓ select, Enter/→ open, ←/Esc back, n new chapter, r refresh, q exit",
            "",
        ]
        if not chapters:
            lines.append("(No chapters. Press n to create one.)")
        for idx, chapter in enumerate(chapters):
            prefix = "> " if idx == selected else "  "
            cid = chapter.get("id")
            title = chapter.get("name") or "(untitled chapter)"
            words = int(chapter.get("words") or 0)
            lines.append(f"{prefix}{idx + 1:02d}. {title}")
            lines.append(f"   chapterId:{cid}  words:{words}")
        return "\n".join(lines)

    control = FormattedTextControl(text=render)
    kb = KeyBindings()

    @kb.add("up")
    def _up(event):
        nonlocal selected
        if selected > 0:
            selected -= 1
            event.app.invalidate()

    @kb.add("down")
    def _down(event):
        nonlocal selected
        if selected < len(chapters) - 1:
            selected += 1
            event.app.invalidate()

    @kb.add("enter")
    @kb.add("right")
    def _open(event):
        if chapters:
            event.app.exit(result=("open", selected))
        else:
            event.app.exit(result=("new", None))

    @kb.add("left")
    @kb.add("escape")
    def _back(event):
        event.app.exit(result=("back", None))

    @kb.add("q")
    def _quit(event):
        event.app.exit(result=("exit", None))

    @kb.add("n")
    def _new(event):
        event.app.exit(result=("new", None))

    @kb.add("l")
    def _latest(event):
        event.app.exit(result=("latest", None))

    @kb.add("s")
    def _stats(event):
        event.app.exit(result=("stats", None))

    @kb.add("f")
    def _find(event):
        event.app.exit(result=("find", None))

    @kb.add("r")
    def _refresh(event):
        event.app.exit(result=("refresh", None))

    style = Style.from_dict({"": "bg:#1c1c1c #d0d0d0"})
    app = Application(layout=Layout(Window(control)), key_bindings=kb, full_screen=False, style=style)
    return app.run()


def _chapter_lines(book_title: str, chapters: List[Dict[str, Any]], selected: int) -> List[str]:
    lines = [
        f"Catalog - {book_title}",
        "Keys: ↑↓ select, Enter/→ open, ←/Esc back, n new chapter, r refresh, q exit",
        "",
    ]
    if not chapters:
        lines.append("(No chapters. Press n to create one.)")
        return lines
    for idx, chapter in enumerate(chapters):
        prefix = "> " if idx == selected else "  "
        cid = chapter.get("id")
        title = chapter.get("name") or "(untitled chapter)"
        words = int(chapter.get("words") or 0)
        lines.append(f"{prefix}{idx + 1:02d}. {title}")
        lines.append(f"   chapterId:{cid}  words:{words}")
    return lines


def _select_chapter_windows(book_title: str, chapters: List[Dict[str, Any]]) -> Tuple[str, Optional[int]]:
    import msvcrt

    selected = 0
    while True:
        _clear_terminal()
        print("\n".join(_chapter_lines(book_title, chapters, selected)))
        key = msvcrt.getwch()

        if key in ("\x00", "\xe0"):
            key2 = msvcrt.getwch()
            if key2 == "H":  # up
                if selected > 0:
                    selected -= 1
            elif key2 == "P":  # down
                if selected < len(chapters) - 1:
                    selected += 1
            elif key2 == "M":  # right
                if chapters:
                    return "open", selected
                return "new", None
            elif key2 == "K":  # left
                return "back", None
            continue

        if key == "\r":  # enter
            if chapters:
                return "open", selected
            return "new", None
        if key == "\x1b":  # esc
            return "back", None
        low = key.lower()
        if low == "q":
            return "exit", None
        if low == "n":
            return "new", None
        if low == "l":
            return "latest", None
        if low == "s":
            return "stats", None
        if low == "f":
            return "find", None
        if low == "r":
            return "refresh", None


def _select_chapter(book_title: str, chapters: List[Dict[str, Any]]) -> Tuple[str, Optional[int]]:
    try:
        return _select_chapter_prompt_toolkit(book_title, chapters)
    except Exception:
        if os.name == "nt" and sys.stdin.isatty() and sys.stdout.isatty():
            try:
                return _select_chapter_windows(book_title, chapters)
            except Exception:
                pass
        print(f"Catalog - {book_title}")
        for idx, chapter in enumerate(chapters, 1):
            print(f"{idx:02d}. {chapter.get('name')} (ID={chapter.get('id')})")
        raw = input("Input index to open, n new, l latest, s stats, f find, b back, r refresh, q exit: ").strip().lower()
        if raw in ("b", "back", ""):
            return "back", None
        if raw in ("q", "exit"):
            return "exit", None
        if raw == "n":
            return "new", None
        if raw == "l":
            return "latest", None
        if raw == "s":
            return "stats", None
        if raw == "f":
            return "find", None
        if raw == "r":
            return "refresh", None
        if raw.isdigit():
            i = int(raw) - 1
            if 0 <= i < len(chapters):
                return "open", i
        return "refresh", None


def _normalize_volume_id(value: Any) -> Optional[int]:
    try:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        volume_id = int(value)
    except (TypeError, ValueError):
        return None
    return volume_id if volume_id > 0 else None


def _volume_sort_key(volume: Dict[str, Any]) -> Tuple[int, int, str]:
    try:
        sort_value = int(volume.get("sort"))
    except (TypeError, ValueError):
        sort_value = sys.maxsize
    volume_id = _normalize_volume_id(volume.get("id")) or sys.maxsize
    title = str(volume.get("name") or "")
    return sort_value, volume_id, title


def _chapter_sort_key(chapter: Dict[str, Any], original_index: int) -> Tuple[int, int, int]:
    try:
        sort_value = int(chapter.get("sort"))
    except (TypeError, ValueError):
        sort_value = sys.maxsize
    try:
        chapter_id = int(chapter.get("id") or 0)
    except (TypeError, ValueError):
        chapter_id = 0
    return sort_value, original_index, chapter_id


def _build_catalog_entries(detail: Dict[str, Any]) -> List[Dict[str, Any]]:
    chapters = detail.get("chapters") or []
    volumes = sorted(detail.get("volumes") or [], key=_volume_sort_key)
    grouped: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
    orphaned: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
    ungrouped: List[Tuple[int, Dict[str, Any]]] = []

    for volume in volumes:
        volume_id = _normalize_volume_id(volume.get("id"))
        if volume_id is not None:
            grouped[volume_id] = []

    for chapter_index, chapter in enumerate(chapters):
        volume_id = _normalize_volume_id(chapter.get("volumeId"))
        if volume_id is None:
            ungrouped.append((chapter_index, chapter))
        elif volume_id in grouped:
            grouped[volume_id].append((chapter_index, chapter))
        else:
            orphaned.setdefault(volume_id, []).append((chapter_index, chapter))

    entries: List[Dict[str, Any]] = []
    display_index = 1

    def append_chapters(items: List[Tuple[int, Dict[str, Any]]]) -> None:
        nonlocal display_index
        for chapter_index, chapter in sorted(items, key=lambda item: _chapter_sort_key(item[1], item[0])):
            entries.append(
                {
                    "type": "chapter",
                    "chapter": chapter,
                    "chapter_index": chapter_index,
                    "display_index": display_index,
                }
            )
            display_index += 1

    if ungrouped:
        entries.append({"type": "volume", "title": "未分卷", "volume_id": None})
        append_chapters(ungrouped)

    for volume in volumes:
        volume_id = _normalize_volume_id(volume.get("id"))
        if volume_id is None:
            continue
        entries.append(
            {
                "type": "volume",
                "title": str(volume.get("name") or f"分卷 {volume_id}"),
                "volume_id": volume_id,
            }
        )
        append_chapters(grouped.get(volume_id) or [])

    for volume_id in sorted(orphaned):
        entries.append({"type": "volume", "title": f"分卷 {volume_id}", "volume_id": volume_id})
        append_chapters(orphaned[volume_id])

    return entries


def _catalog_selectable_positions(entries: List[Dict[str, Any]]) -> List[int]:
    return [idx for idx, entry in enumerate(entries) if entry.get("type") == "chapter"]


def _catalog_selected_entry_index(detail: Dict[str, Any], entries: List[Dict[str, Any]]) -> Optional[int]:
    selectable = _catalog_selectable_positions(entries)
    if not selectable:
        return None

    try:
        current_chapter_id = int(detail.get("currentChapterId") or 0)
    except (TypeError, ValueError):
        current_chapter_id = 0

    if current_chapter_id:
        for entry_index in selectable:
            chapter = entries[entry_index].get("chapter") or {}
            try:
                chapter_id = int(chapter.get("id") or 0)
            except (TypeError, ValueError):
                chapter_id = 0
            if chapter_id == current_chapter_id:
                return entry_index
    return selectable[0]


def _find_chapter_index_by_id(detail: Dict[str, Any], chapter_id: int) -> Optional[int]:
    chapters = detail.get("chapters") or []
    for chapter_index, chapter in enumerate(chapters):
        try:
            current_id = int(chapter.get("id") or 0)
        except (TypeError, ValueError):
            current_id = 0
        if current_id == chapter_id:
            return chapter_index
    return None


def _resolve_latest_chapter_index(detail: Dict[str, Any]) -> Optional[int]:
    entries = _build_catalog_entries(detail)
    selected_entry = _catalog_selected_entry_index(detail, entries)
    if selected_entry is not None:
        entry = entries[selected_entry]
        if entry.get("type") == "chapter":
            return int(entry["chapter_index"])

    chapters = detail.get("chapters") or []
    if not chapters:
        return None
    ordered = sorted(enumerate(chapters), key=lambda item: _chapter_sort_key(item[1], item[0]))
    return ordered[-1][0]


def _build_stats_text(book_title: str, detail: Dict[str, Any]) -> str:
    entries = _build_catalog_entries(detail)
    chapters = detail.get("chapters") or []
    total_words = sum(int(chapter.get("words") or 0) for chapter in chapters)
    lines = [
        f"Total chapters: {len(chapters)}",
        f"Total words: {total_words}",
        "",
    ]
    for entry in entries:
        if entry.get("type") == "volume":
            lines.append(f"[{entry.get('title') or 'Untitled Volume'}]")
            continue
        chapter = entry.get("chapter") or {}
        display_index = int(entry.get("display_index") or 0)
        title = str(chapter.get("name") or "(untitled chapter)")
        words = int(chapter.get("words") or 0)
        lines.append(f"{display_index:02d}. {title} - {words}")
    return "\n".join(lines)


def _select_search_result(book_title: str, keyword: str, results: List[Dict[str, Any]]) -> Tuple[str, Optional[int]]:
    title = f"Find - {book_title}"
    lines = [
        f"Keyword: {keyword}",
        "",
    ]
    if not results:
        lines.append("No results.")
        _show_text_window(title, "\n".join(lines), height=10)
        return "back", None

    for idx, item in enumerate(results, 1):
        lines.append(f"{idx:02d}. {item['title']} (ID={item['chapter_id']})")
        for snippet in item["snippets"]:
            lines.append(f"   {snippet}")
        lines.append("")

    print("\n".join(lines).rstrip())
    raw = input("Input result number to open, Enter to return: ").strip().lower()
    if not raw:
        return "back", None
    if raw.isdigit():
        wanted = int(raw)
        if 1 <= wanted <= len(results):
            return "open", int(results[wanted - 1]["chapter_index"])
    return "back", None


def _search_book_content(
    client: ApiClient,
    book_id: int,
    book_title: str,
    detail: Dict[str, Any],
) -> Optional[int]:
    keyword = _prompt_text("Keyword", required=False).strip()
    if not keyword:
        return None

    response = client.call("POST", "/api/write/search/content", {"bookId": book_id, "keyword": keyword, "page": 1}) or {}
    raw_results = response.get("results") or []
    results: List[Dict[str, Any]] = []
    for item in raw_results:
        try:
            chapter_id = int(item.get("chapterId") or 0)
        except (TypeError, ValueError):
            continue
        chapter_index = _find_chapter_index_by_id(detail, chapter_id)
        if chapter_index is None:
            continue
        chapter = (detail.get("chapters") or [])[chapter_index]
        title = str(chapter.get("name") or f"chapter-{chapter_id}")
        paragraphs = item.get("paragraphs") or []
        snippets = []
        for paragraph in paragraphs[:3]:
            snippet = _html_to_terminal_text(str(paragraph or "")).strip()
            if snippet:
                snippets.append(snippet)
        results.append(
            {
                "chapter_id": chapter_id,
                "chapter_index": chapter_index,
                "title": title,
                "snippets": snippets or ["(matched content hidden)"],
            }
        )

    if not results:
        for chapter_index, chapter in enumerate(detail.get("chapters") or []):
            try:
                chapter_id = int(chapter.get("id") or 0)
            except (TypeError, ValueError):
                continue
            _, content = _load_chapter_text(client, book_id, chapter_id)
            hits = []
            for line_no, line in enumerate(content.splitlines(), 1):
                if keyword in line:
                    hits.append(f"L{line_no}: {line.strip()}")
                if len(hits) >= 3:
                    break
            if hits:
                results.append(
                    {
                        "chapter_id": chapter_id,
                        "chapter_index": chapter_index,
                        "title": str(chapter.get("name") or f"chapter-{chapter_id}"),
                        "snippets": hits,
                    }
                )

    action, chapter_index = _select_search_result(book_title, keyword, results)
    if action == "open":
        return chapter_index
    return None


def _render_catalog_lines(
    book_title: str,
    entries: List[Dict[str, Any]],
    selected_entry_index: Optional[int],
) -> List[str]:
    lines = [
        f"Catalog - {book_title}",
        "Keys: Up/Down select, Enter/Right open, Left/Esc back, n new, l latest, s stats, f find, r refresh, q exit",
        "",
    ]
    if not entries:
        lines.append("(No chapters. Press n to create one.)")
        return lines

    has_chapters = False
    for entry_index, entry in enumerate(entries):
        if entry.get("type") == "volume":
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"[{entry.get('title') or '未命名分卷'}]")
            continue

        has_chapters = True
        chapter = entry.get("chapter") or {}
        prefix = "> " if entry_index == selected_entry_index else "  "
        title = str(chapter.get("name") or "(untitled chapter)")
        chapter_id = chapter.get("id")
        words = int(chapter.get("words") or 0)
        display_index = int(entry.get("display_index") or 0)
        lines.append(f"{prefix}{display_index:02d}. {title}")
        lines.append(f"   chapterId:{chapter_id}  words:{words}")

    if not has_chapters:
        if lines and lines[-1] != "":
            lines.append("")
        lines.append("(No chapters. Press n to create one.)")
    return lines


def _select_catalog_prompt_toolkit(book_title: str, detail: Dict[str, Any]) -> Tuple[str, Optional[int]]:
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style

    entries = _build_catalog_entries(detail)
    chapter_positions = _catalog_selectable_positions(entries)
    selected_entry_index = _catalog_selected_entry_index(detail, entries)
    selected = chapter_positions.index(selected_entry_index) if selected_entry_index in chapter_positions else 0

    def render() -> str:
        current_index = chapter_positions[selected] if chapter_positions else None
        return "\n".join(_render_catalog_lines(book_title, entries, current_index))

    control = FormattedTextControl(text=render)
    kb = KeyBindings()

    @kb.add("up")
    def _up(event):
        nonlocal selected
        if chapter_positions and selected > 0:
            selected -= 1
            event.app.invalidate()

    @kb.add("down")
    def _down(event):
        nonlocal selected
        if chapter_positions and selected < len(chapter_positions) - 1:
            selected += 1
            event.app.invalidate()

    @kb.add("enter")
    @kb.add("right")
    def _open(event):
        if chapter_positions:
            chapter_entry = entries[chapter_positions[selected]]
            event.app.exit(result=("open", int(chapter_entry["chapter_index"])))
            return
        event.app.exit(result=("new", None))

    @kb.add("left")
    @kb.add("escape")
    def _back(event):
        event.app.exit(result=("back", None))

    @kb.add("q")
    def _quit(event):
        event.app.exit(result=("exit", None))

    @kb.add("n")
    def _new(event):
        event.app.exit(result=("new", None))

    @kb.add("l")
    def _latest(event):
        event.app.exit(result=("latest", None))

    @kb.add("s")
    def _stats(event):
        event.app.exit(result=("stats", None))

    @kb.add("f")
    def _find(event):
        event.app.exit(result=("find", None))

    @kb.add("r")
    def _refresh(event):
        event.app.exit(result=("refresh", None))

    style = Style.from_dict({"": "bg:#1c1c1c #d0d0d0"})
    app = Application(layout=Layout(Window(control)), key_bindings=kb, full_screen=False, style=style)
    return app.run()


def _select_catalog_windows(book_title: str, detail: Dict[str, Any]) -> Tuple[str, Optional[int]]:
    import msvcrt

    entries = _build_catalog_entries(detail)
    chapter_positions = _catalog_selectable_positions(entries)
    selected_entry_index = _catalog_selected_entry_index(detail, entries)
    selected = chapter_positions.index(selected_entry_index) if selected_entry_index in chapter_positions else 0

    while True:
        _clear_terminal()
        current_index = chapter_positions[selected] if chapter_positions else None
        print("\n".join(_render_catalog_lines(book_title, entries, current_index)))
        key = msvcrt.getwch()

        if key in ("\x00", "\xe0"):
            key2 = msvcrt.getwch()
            if key2 == "H":
                if chapter_positions and selected > 0:
                    selected -= 1
            elif key2 == "P":
                if chapter_positions and selected < len(chapter_positions) - 1:
                    selected += 1
            elif key2 == "M":
                if chapter_positions:
                    chapter_entry = entries[chapter_positions[selected]]
                    return "open", int(chapter_entry["chapter_index"])
                return "new", None
            elif key2 == "K":
                return "back", None
            continue

        if key == "\r":
            if chapter_positions:
                chapter_entry = entries[chapter_positions[selected]]
                return "open", int(chapter_entry["chapter_index"])
            return "new", None
        if key == "\x1b":
            return "back", None
        low = key.lower()
        if low == "q":
            return "exit", None
        if low == "n":
            return "new", None
        if low == "l":
            return "latest", None
        if low == "s":
            return "stats", None
        if low == "f":
            return "find", None
        if low == "r":
            return "refresh", None


def _select_catalog(book_title: str, detail: Dict[str, Any]) -> Tuple[str, Optional[int]]:
    entries = _build_catalog_entries(detail)
    try:
        return _select_catalog_prompt_toolkit(book_title, detail)
    except Exception:
        if os.name == "nt" and sys.stdin.isatty() and sys.stdout.isatty():
            try:
                return _select_catalog_windows(book_title, detail)
            except Exception:
                pass

        print("\n".join(_render_catalog_lines(book_title, entries, None)))
        raw = input("Input index to open, n new, b back, r refresh, q exit: ").strip().lower()
        if raw in ("b", "back", ""):
            return "back", None
        if raw in ("q", "exit"):
            return "exit", None
        if raw == "n":
            return "new", None
        if raw == "r":
            return "refresh", None
        if raw.isdigit():
            wanted = int(raw)
            for entry in entries:
                if entry.get("type") != "chapter":
                    continue
                chapter = entry.get("chapter") or {}
                chapter_id = chapter.get("id")
                if int(entry.get("display_index") or 0) == wanted:
                    return "open", int(entry["chapter_index"])
                if chapter_id is not None and str(chapter_id) == raw:
                    return "open", int(entry["chapter_index"])
        return "refresh", None


def _chapter_write_mode(client: ApiClient, book_id: int, chapter_id: int) -> None:
    _, content = _load_chapter_text(client, book_id, chapter_id)
    print("Write mode: each line auto-saved. Type 'exit' to stop.")
    while True:
        line = input("> ")
        if line.strip().lower() == "exit":
            return
        line = line.rstrip()
        if content:
            content = content.rstrip("\n") + "\n\n" + line
        else:
            content = line
        if not content.strip():
            print("(blank content not saved)")
            continue
        _save_chapter_text(client, book_id, chapter_id, content)
        _clear_terminal()
        print("(saved, hidden)")


def _chapter_shell(
    client: ApiClient,
    state: Dict[str, Any],
    book_id: int,
    chapter_id: int,
    chapter_title: str,
    editor: Optional[str],
) -> str:
    command_names = {"w", "show", "r", "copy", "save", "edit", "title", "del", "delete", "clear", "help", "back", "q", "quit", "exit"}

    while True:
        help_language = _normalize_help_language(state.get("help_language")) or _default_help_language()
        command_hints, command_completions, usage_hints, default_toolbar = _build_chapter_command_prompt_data(help_language)
        raw = _read_shell_command_nav(
            f"chapter:{chapter_title}> ",
            command_hints,
            command_completions=command_completions,
            usage_hints=usage_hints,
            default_toolbar=default_toolbar,
            enable_left_back=True,
            enable_right_cat=False,
        )
        if raw == "__back__":
            return "back"
        cmd = _normalize_shell_command(raw, command_names)
        if not cmd:
            continue
        if cmd in ("/back", "back"):
            return "back"
        if cmd in ("/q", "q", "/exit", "exit", "/quit", "quit"):
            return "exit"
        if cmd.startswith("/help") or cmd.startswith("help"):
            parts = shlex.split(cmd.lstrip("/"), posix=(os.name != "nt"))
            current_language = _normalize_help_language(state.get("help_language")) or _default_help_language()
            target_language = current_language
            if len(parts) > 1:
                raw_language = parts[1]
                if str(raw_language).strip().lower() in {"toggle", "switch", "切换"}:
                    target_language = _toggle_help_language(current_language)
                else:
                    normalized_language = _normalize_help_language(raw_language)
                    if normalized_language is None:
                        print("Help language must be zh/en. Examples: /help zh, /help en, /help toggle")
                        continue
                    target_language = normalized_language
                state["help_language"] = target_language
                _save_online_state(state)
            title, help_text = _build_chapter_help_text(target_language)
            _show_text_window(title, help_text, height=22, start_at_top=True)
            continue
        if cmd in ("/clear", "clear"):
            _clear_terminal()
            continue
        if cmd in ("/w", "w"):
            _chapter_write_mode(client, book_id, chapter_id)
            continue
        if cmd.startswith("/show") or cmd.startswith("show"):
            parts = shlex.split(cmd.lstrip("/"), posix=(os.name != "nt"))
            try:
                n, start_at_top = _parse_window_args(parts[1:], default_height=5, default_start_at_top=False)
            except ValueError as exc:
                print(f"{exc}. Use /show [N] [top|bottom].")
                continue
            _, content = _load_chapter_text(client, book_id, chapter_id)
            _show_text_window(chapter_title, content, height=n, start_at_top=start_at_top)
            continue
        if cmd.startswith("/r") or cmd == "r":
            parts = shlex.split(cmd.lstrip("/"), posix=(os.name != "nt"))
            try:
                n, start_at_top = _parse_window_args(parts[1:], default_height=5, default_start_at_top=True)
            except ValueError as exc:
                print(f"{exc}. Use /r [N] [top|bottom].")
                continue
            _, content = _load_chapter_text(client, book_id, chapter_id)
            new_content = _read_edit_text_window(chapter_title, content, height=n, start_at_top=start_at_top)
            if new_content != content:
                _save_chapter_text(client, book_id, chapter_id, new_content)
                print("Saved from read window.")
            continue
        if cmd in ("/copy", "copy"):
            _, content = _load_chapter_text(client, book_id, chapter_id)
            ok, err = _copy_text_to_clipboard(content)
            print("Copied." if ok else f"Copy failed: {err}")
            continue
        if cmd in ("/save", "save"):
            content = _prompt_multiline("Input chapter content")
            if not content.strip():
                print("Skip empty content.")
                continue
            _save_chapter_text(client, book_id, chapter_id, content)
            print("Saved.")
            continue
        if cmd.startswith("/edit") or cmd.startswith("edit"):
            parts = shlex.split(cmd.lstrip("/"), posix=(os.name != "nt"))
            use_editor = parts[1] if len(parts) > 1 else editor
            _, old_content = _load_chapter_text(client, book_id, chapter_id)
            new_content = _open_external_editor(old_content, chapter_title, use_editor)
            if new_content != old_content:
                _save_chapter_text(client, book_id, chapter_id, new_content)
                print("Saved from editor.")
            else:
                print("No changes.")
            continue
        if cmd.startswith("/title") or cmd.startswith("title"):
            title = cmd.split(maxsplit=1)[1].strip() if " " in cmd else _prompt_text("New title")
            if not title:
                print("Title required.")
                continue
            client.call("PUT", f"/api/write/{book_id}/chapters/{chapter_id}/title", {"title": title})
            chapter_title = title
            print("Title updated.")
            continue
        if cmd in ("/del", "del", "/delete", "delete"):
            if not _prompt_yes_no(f"Delete chapter '{chapter_title}'?", default_no=True):
                print("Canceled.")
                continue
            client.call("DELETE", f"/api/write/{book_id}/chapters/{chapter_id}")
            print("Deleted.")
            return "refresh"
        print("Unknown chapter command. Use /help for detailed usage and examples.")


def _book_loop(client: ApiClient, state: Dict[str, Any], book: Dict[str, Any], editor: Optional[str]) -> str:
    book_id = int(book.get("id"))
    book_title = str(book.get("title") or book_id)
    state["active_book_id"] = book_id
    _save_online_state(state)

    while True:
        detail = client.call("POST", "/api/write/fmp", {"bookId": book_id}) or {}
        chapters = detail.get("chapters") or []
        action, idx = _select_catalog(book_title, detail)

        if action == "exit":
            return "exit"
        if action == "back":
            return "back"
        if action == "refresh":
            continue
        if action == "stats":
            _show_text_window(f"Stats - {book_title}", _build_stats_text(book_title, detail), height=12)
            continue
        if action == "find":
            found_index = _search_book_content(client, book_id, book_title, detail)
            if found_index is None:
                continue
            idx = found_index
            action = "open"
        if action == "latest":
            latest_index = _resolve_latest_chapter_index(detail)
            if latest_index is None:
                print("No chapters yet.")
                continue
            idx = latest_index
            action = "open"
        if action == "new":
            title = _prompt_text("New chapter title")
            chapter_id = client.call(
                "POST",
                f"/api/write/{book_id}/chapters",
                {"name": title, "content": _terminal_text_to_html("init"), "words": 4},
            )
            print(f"Created chapter: {title} (ID={chapter_id})")
            result = _chapter_shell(client, state, book_id, int(chapter_id), title, editor)
            if result == "exit":
                return "exit"
            continue
        if action == "open" and idx is not None:
            chapter = chapters[idx]
            chapter_id = int(chapter.get("id"))
            chapter_title = str(chapter.get("name") or f"chapter-{chapter_id}")
            result = _chapter_shell(client, state, book_id, chapter_id, chapter_title, editor)
            if result == "exit":
                return "exit"
            continue


def run_online(base_url: Optional[str] = None, token: Optional[str] = None, editor: Optional[str] = None) -> None:
    state = _load_online_state()
    if base_url:
        state["base_url"] = base_url
    if token:
        state["token"] = token
    if not state.get("base_url"):
        state["base_url"] = DEFAULT_BASE_URL
    _save_online_state(state)

    print("Momo Online mode")
    print(f"Server: {state['base_url']}")

    while True:
        client = ApiClient(state["base_url"], state.get("token"))
        if not state.get("token"):
            print("Please login first.")
            _login_flow(state)
            client = ApiClient(state["base_url"], state.get("token"))

        try:
            books = client.call("GET", "/api/book/list") or []
        except AuthError:
            print("Login expired, please login again.")
            state["token"] = ""
            _save_online_state(state)
            continue
        except OnlineError as exc:
            print(f"[ERROR] {exc}")
            return

        action, idx = _select_bookshelf(
            books=books,
            active_book_id=state.get("active_book_id"),
            base_url=state.get("base_url") or DEFAULT_BASE_URL,
            email=state.get("email") or "",
        )

        if action == "exit":
            print("Bye.")
            return
        if action == "refresh":
            continue
        if action == "login":
            try:
                _login_flow(state)
            except OnlineError as exc:
                print(f"[ERROR] {exc}")
            continue
        if action == "new":
            try:
                title = _prompt_text("Book title")
                author_default = state.get("author_name") or (state.get("email", "").split("@")[0] if state.get("email") else "")
                author_name = _prompt_text("Author name", default=author_default or None)
                book_id = client.call("POST", "/api/book/create", {"title": title, "authorName": author_name})
                state["author_name"] = author_name
                state["active_book_id"] = int(book_id)
                _save_online_state(state)
                print(f"Created book: {title} (ID={book_id})")
            except OnlineError as exc:
                print(f"[ERROR] {exc}")
            continue
        if action == "open" and idx is not None:
            if idx < 0 or idx >= len(books):
                continue
            selected = books[idx]
            result = _book_loop(client, state, selected, editor)
            if result == "exit":
                print("Bye.")
                return
