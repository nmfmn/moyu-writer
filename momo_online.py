#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Online mode for momo-writer, backed by musey springboot APIs."""

from __future__ import annotations

import json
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


def _read_shell_command_nav(
    prompt_text: str,
    command_hints: Dict[str, str],
    enable_left_back: bool = False,
    enable_right_cat: bool = False,
) -> str:
    try:
        from prompt_toolkit.application.current import get_app
        from prompt_toolkit.completion import Completer, Completion
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.shortcuts import prompt

        class SlashCompleter(Completer):
            def get_completions(self, document, complete_event):
                text = document.text_before_cursor.lstrip()
                for command, meta in command_hints.items():
                    if command.startswith(text):
                        yield Completion(command, start_position=-len(text), display_meta=meta)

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
    book_id: int,
    chapter_id: int,
    chapter_title: str,
    editor: Optional[str],
) -> str:
    command_names = {"w", "show", "r", "copy", "save", "edit", "title", "del", "delete", "clear", "help", "back", "q", "quit", "exit"}
    command_hints = {
        "/w": "line-by-line auto save",
        "/show": "show last N lines",
        "/r": "read from chapter start",
        "/copy": "copy whole chapter",
        "/save": "overwrite content by multi-line input",
        "/edit": "open external editor",
        "/title": "rename chapter title",
        "/del": "delete chapter",
        "/clear": "clear terminal",
        "/back": "back to catalog",
        "/q": "exit online mode",
    }

    while True:
        raw = _read_shell_command_nav(
            f"chapter:{chapter_title}> ",
            command_hints,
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
        if cmd in ("/help", "help"):
            print("Commands: /w, /show [N], /r [N], /copy, /save, /edit, /title <name>, /del, /clear, /back, /q")
            continue
        if cmd in ("/clear", "clear"):
            _clear_terminal()
            continue
        if cmd in ("/w", "w"):
            _chapter_write_mode(client, book_id, chapter_id)
            continue
        if cmd.startswith("/show") or cmd.startswith("show"):
            parts = shlex.split(cmd.lstrip("/"), posix=(os.name != "nt"))
            n = 5
            if len(parts) > 1:
                n = max(1, int(parts[1]))
            _, content = _load_chapter_text(client, book_id, chapter_id)
            _show_text_window(chapter_title, content, height=n)
            continue
        if cmd.startswith("/r") or cmd == "r":
            parts = shlex.split(cmd.lstrip("/"), posix=(os.name != "nt"))
            n = 5
            if len(parts) > 1:
                n = max(1, int(parts[1]))
            _, content = _load_chapter_text(client, book_id, chapter_id)
            _show_text_window(chapter_title, content, height=n, start_at_top=True)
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
        print("Unknown chapter command. Use /help.")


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
            result = _chapter_shell(client, book_id, int(chapter_id), title, editor)
            if result == "exit":
                return "exit"
            continue
        if action == "open" and idx is not None:
            chapter = chapters[idx]
            chapter_id = int(chapter.get("id"))
            chapter_title = str(chapter.get("name") or f"chapter-{chapter_id}")
            result = _chapter_shell(client, book_id, chapter_id, chapter_title, editor)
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
