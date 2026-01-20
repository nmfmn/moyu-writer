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
