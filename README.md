# Momo Writer 🍑

![PyPI - Version](https://img.shields.io/pypi/v/momo-writer)
![PyPI - Python Version](https://img.shields.io/pypi/pyversions/momo-writer)
![License](https://img.shields.io/pypi/l/momo-writer)

Momo Writer 是一个沉浸式的命令行小说写作工具，专为希望在终端中专注于文字创作的作者设计。

Momo Writer is an immersive CLI novel writing tool designed for authors who want to focus on text creation in the terminal.

## ✨ 特性 Features

- **沉浸式写作**：纯净的命令行界面，支持逐行写作与自动保存。
- **项目管理**：自动管理小说章节、字数统计、目录浏览。
- **多小说支持**：自动记录并切换多本小说项目。
- **交互式操作**：通过方向键选择菜单，无需记忆复杂指令。
- **原生体验**：支持在文件管理器中一键打开目录 (`/folder`)。
- **纯文本存储**：章节内容以 Markdown 格式存储，自由掌控数据。

## 📦 安装 Installation

直接通过 pip 安装：

```bash
pip install momo-writer
```

或者从源码安装（开发模式）：

```bash
git clone https://github.com/yourusername/momo-writer.git
cd momo-writer
pip install -e .
```

## 🚀 快速开始 Quick Start

安装完成后，在终端直接输入：

```bash
momo
```

如果是首次使用，`momo` 会引导您创建一个新的小说项目：
1. **快速创建**：在默认目录（`~/momo_novels`）下自动创建。
2. **当前目录**：在当前文件夹初始化项目。
3. **自定义路径**：指定任意路径。

## 📖 命令列表 Commands

在 momo shell (`momo>`) 中，支持以下命令（支持 Tab 自动补全）：

### 常用命令
- 大多数命令前面的 `/` 都可以省略，例如 `new 第一章`、`open 1`、`find 关键词`。
- `/new <标题>`：新建章节并直接开始写作。
- `/cat` (兼容 `/catlog`、`/catalog`)：浏览目录，使用 **↑ ↓** 选择章节，**→** 或 **Enter** 打开，**←** 或 **Esc** 返回。
- `/copy <章节编号或标题>`：复制指定章节全文到剪贴板，支持编号、标题，或 `copy latest`。
- `/export [文件名]`：按章节顺序合并导出全书，默认导出到小说根目录。
- `/latest`：直接打开最新一章。
- `/stats`：查看全书字数统计。
- `/folder`：在文件管理器中打开当前小说目录。
- `/clear`：清空当前命令行展示内容。
- `/help`：查看所有可用命令。
- `/exit` (或 `/q`)：退出程序。

书内主界面还支持快捷键：
- 空输入时按 **→**：等同于输入 `/cat`，直接进入目录。
- 从全局书单进入一本书后，空输入时按 **←**：返回书单。

从全局书单选择一本书后，会直接先显示章节目录。

### 章节操作
- `/open <编号>`：通过序号打开章节。
- `/rename <编号> <新标题>`：重命名章节。
- `/del <编号>`：删除章节（需确认）。
- `/find <关键词>`：全文搜索关键词。

### 写作模式
进入章节后 (`chapter: title>`)：
- `/w`：进入**专注写作模式**。此时输入的一行即为一个段落，**回车自动保存**。输入 `exit` 退出写作。
- `/show [行数]`：预览当前章节内容的最后 N 行（默认 5 行），关闭预览后自动清屏。
- `/copy`：复制当前章节全文到剪贴板。
- `/clear`：清空当前终端里刚才展示的内容，便于继续写作。
- `/back`：返回目录或上一级。
- 空输入时按 **←**：直接返回目录。

## 📂 目录结构 Directory Structure

momo 创建的小说项目结构如下：

```text
MyNovel/
├── .momo/
│   ├── novel.json    # 小说元数据与索引
│   └── chapters/     # 存放实际章节文件
│       ├── 0001_第一章.md
│       ├── 0002_第二章.md
│       └── ...
```

章节内容以纯 Markdown 文本存储，您可以随时使用其他编辑器（如 VS Code, Typora）打开修改，`momo` 会自动同步。

## 🛠️ 开发 Development

欢迎提交 Issue 和 PR！

```bash
# 安装构建依赖
pip install build twine

# 构建发布包
python -m build

# 发布到 PyPI
twine upload dist/*
```

## License

MIT License

## Online Mode (Musey Backend)

This repository now includes an online mode that connects directly to the Spring Boot backend.

```bash
momo online
```

Key behavior:

- Starts from a bookshelf page by default
- Use `Up/Down` to select a book, with a sliding 5-book viewport
- Press `Enter` or `Right` to open selected book
- Catalog groups chapters by backend volumes and keeps ungrouped chapters under `未分卷`
- In catalog view, `l` opens latest, `s` shows stats, and `f` searches chapter text
- In catalog view, use `Left` to go back to bookshelf
- Chapter content is shown as plain text in terminal and converted back to HTML on save
- In chapter shell, use `/w` for line-by-line auto-save writing, `/show [N] [top|bottom]` for read-only preview, and `/r [N] [top|bottom]` for line-by-line reading/editing
- Examples: `/show top`, `/show 10 top`, `/r end`, `/r 15 bottom`

Chapter shell quick reference:

```text
/help [zh|en|toggle]
  Open help in the current language, or switch help language first.
  Examples: /help zh, /help en, /help toggle

/w
  Append one line at a time and auto-save each line.
  Type exit on a single line to stop.

/show [N] [top|bottom]
  Read-only preview window.
  N is the window height. Default: 5.
  Default position: bottom.
  Examples: /show, /show top, /show 10 top

/r [N] [top|bottom]
  Read and edit window.
  N is the window height. Default: 5.
  Default position: top.
  Examples: /r, /r end, /r 15 bottom

Inside /r:
  Up/Down or j/k     move current line
  PageUp/PageDown    jump by one window
  Enter or e         edit current line
  o                  insert below
  d                  delete current line
  Esc or q           save and close
```

The selected help language is saved in `~/.momo_config/online.json`.
In terminals with `prompt_toolkit`, typing commands such as `/help`, `/show`, or `/r` will also show optional-argument completions and a live hint bar.

You can also override backend URL:

```bash
momo online --base-url https://musey.site
```
