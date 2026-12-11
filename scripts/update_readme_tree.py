#!/usr/bin/env python3
"""Обновляет дерево в README.md и добавляет к файлам их докстринги."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
IGNORE_DIRS = {
    "__pycache__",
    ".git",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".vscode",
}
DOCSTRING_ROOTS = ("app", "tests")
SECTION_HEADER_MARKER = "### Структура проекта"
NAME_COLUMN = 48
MAX_FIRST_LINE = 100
WRAP = 72


def wrap_text(text: str, width: int) -> list[str]:
    out = []
    s = text.strip()
    while s:
        if len(s) <= width:
            out.append(s)
            break
        pos = s.rfind(" ", 0, width + 1)
        if pos <= 0:
            pos = width
        out.append(s[:pos].strip())
        s = s[pos:].strip()
    return out


def get_module_docstring_first_line(file_path: Path) -> str | None:
    try:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    lines = raw.splitlines()
    start = 0
    for i, line in enumerate(lines):
        s = line.strip()
        if not s or s.startswith("#!"):
            start = i + 1
            continue
        if s.startswith("#") and ("coding" in s or "coding=" in s):
            start = i + 1
            continue
        break
    text = "\n".join(lines[start:]).lstrip()
    if not text.startswith('"""') and not text.startswith("'''"):
        return None
    quote = '"""' if text.startswith('"""') else "'''"
    rest = text[len(quote) :]
    end = rest.find(quote)
    if end == -1:
        return None
    doc = rest[:end].strip()
    if not doc:
        return None
    return doc.split("\n")[0].strip() or None


def build_tree(directory: Path, prefix: str = "") -> list[str]:
    parts = list(directory.iterdir())
    dirs = sorted([p for p in parts if p.is_dir() and p.name not in IGNORE_DIRS])
    files = sorted([p for p in parts if p.is_file()])
    result = []

    for i, (path, is_dir) in enumerate(entries := [(d, True) for d in dirs] + [(f, False) for f in files]):
        is_last = i == len(entries) - 1
        conn = "└── " if is_last else "├── "
        name = path.name
        line = prefix + conn + name

        if is_dir:
            result.append(line)
            result.extend(build_tree(path, prefix + ("    " if is_last else "│   ")))
        else:
            if path.suffix == ".py":
                try:
                    rel = path.relative_to(ROOT)
                except ValueError:
                    rel = path
                rel_str = str(rel).replace("\\", "/")
                if any(rel_str == d or rel_str.startswith(d + "/") for d in DOCSTRING_ROOTS):
                    doc = get_module_docstring_first_line(path)
                    if doc:
                        pad = max(1, NAME_COLUMN - len(line))
                        start_str = "— " + doc
                        space_on_first = MAX_FIRST_LINE - len(line) - pad - 2
                        if len(start_str) <= space_on_first:
                            result.append(line + " " * pad + start_str)
                        else:
                            cut = start_str[: space_on_first + 1].rfind(" ")
                            if cut <= 2:
                                cut = space_on_first
                            first_part = start_str[:cut].strip()
                            rest = start_str[cut:].strip()
                            result.append(line + " " * pad + first_part)
                            if rest:
                                cont = prefix + ("    " if is_last else "│   ")
                                doc_start_col = NAME_COLUMN + 2  # после «— »
                                cont_pad = max(0, doc_start_col - len(cont))
                                for part in wrap_text(rest, WRAP):
                                    result.append(cont + " " * cont_pad + part)
                        continue
            result.append(line)
    return result


def main() -> None:
    lines = [".", ""] + build_tree(ROOT)
    tree_output = "\n".join(lines).strip()

    text = README.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(SECTION_HEADER_MARKER) + r"[^\n]*\n```\n.*?```",
        re.DOTALL,
    )
    replacement = f"{SECTION_HEADER_MARKER}:\n```\n{tree_output}\n```"
    new_text, n = pattern.subn(replacement, text, count=1)

    if n == 0:
        raise SystemExit("В README не найдена секция «Структура проекта» с блоком ``` ... ```")

    README.write_text(new_text, encoding="utf-8")
    print("README.md обновлён.")


if __name__ == "__main__":
    main()
