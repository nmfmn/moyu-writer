# momo writer - Agent Notes

This repository contains a CLI novel writing tool called `momo`.

## Quick usage

```bash
momo init
momo
```

## Key behavior

- `momo` runs an interactive shell for a selected novel project.
- If run outside a project, it shows a global novel list and lets the user choose one.
- `momo init` is an interactive flow with options:
  1) Create in default root (enter title)
  2) Create in current directory (enter title)
  3) Create at a specified path (enter path + title)
  4) Exit
- Each novel stores metadata in `.momo/novel.json` and chapters under `.momo/chapters`.

## Global config

- File: `~/.momo/config.json`
- Fields: `default_root`, `novels` (array of `{path, title}`)

## Entry points

- Python entry: `momo.py` (`main()` function)
- pip script: `pyproject.toml` exposes `momo = momo:main`

## Commands overview

Top level:
- `/catlog` `/catalog` list chapters (arrow navigation)
- `/new <title>` create chapter
- `/open <num>` open chapter
- `/latest` open newest chapter
- `/rename <num> <title>` rename chapter + file
- `/del <num>` delete chapter + file
- `/stats` count characters
- `/find <keyword>` search
- `/exit` `/q` quit

Chapter level:
- `/w` write line-by-line (auto-save per paragraph)
- `/show [lines]` preview with scrolling (default 5 lines)
- `/back` return
- `/exit` `/q` quit

## Online mode

- Entry command: `momo online`
- Main implementation file: `momo_online.py`
- Default backend base URL: `https://musey.site`
- Online session/config file: `~/.momo_config/online.json`
- `prompt_toolkit` is required for the richer interactive experience (slash completion, arrow-key navigation, scrollable preview)

## Online interaction model

- Startup opens a bookshelf view by default.
- The bookshelf uses a sliding 5-book viewport instead of rendering the whole list at once.
- `Up/Down` moves selection, `Enter/Right` opens the selected book, `Left/Esc` exits the bookshelf.
- Catalog view is grouped by backend volumes; chapters without a volume are shown under `未分卷`.
- Catalog shortcuts:
  - `n` create chapter
  - `l` open latest chapter
  - `s` show book stats
  - `f` search chapter text
  - `r` refresh
- Chapter shell shortcuts:
  - `/w` line-by-line writing
  - `/show [N]` open a scrollable preview starting near the end
  - `/r [N]` open a scrollable preview starting from the top
  - `/copy`, `/save`, `/edit`, `/title`, `/del`, `/clear`, `/back`, `/q`

## Online content handling

- Backend chapter content is stored as HTML because the web editor uses Tiptap.
- Terminal mode should present chapter content as plain text.
- Read path: convert backend HTML to terminal-friendly plain text before showing or editing.
- Write path: convert terminal plain text back into paragraph HTML before saving.
- Preserve paragraph breaks and line breaks, but rich-text styling is currently not preserved after saving from CLI.

## Online development notes

- Keep online mode behavior aligned with the local `momo.py` experience where practical.
- When adding keyboard shortcuts, update all three paths together:
  - prompt_toolkit selector
  - Windows `msvcrt` fallback
  - plain input fallback
- If a feature is only added to one interaction path, users will experience inconsistent behavior depending on terminal capabilities.
