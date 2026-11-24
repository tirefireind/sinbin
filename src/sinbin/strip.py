"""Blank out comments and string literals so a regex only sees code.

Every blanked character becomes a space and newlines stay put, so line and column
numbers in the stripped text are those of the original. String delimiters are
kept (`"   "`), so `f("x")` still looks like a call. This is a lexer for counting,
not a parser: it knows each language's comment and string syntax and nothing else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Syntax:
    line: tuple[str, ...] = ()
    block: tuple[tuple[str, str], ...] = ()
    nested_block: bool = False
    # Longest first: `"""` must be tried before `"`.
    strings: tuple[str, ...] = ()
    # A single-quoted char literal pattern for languages where `'` also starts a
    # lifetime or label (Rust), so `'` can't simply be a string delimiter.
    char: re.Pattern[str] | None = None
    # Rust raw strings: r"..", r#".."#, br##".."##.
    rust_raw: bool = False


_C_CHAR = re.compile(r"'(?:\\.|[^'\\\n])'")
_RUST_CHAR = re.compile(r"b?'(?:\\u\{[0-9a-fA-F]{1,6}\}|\\.|[^'\\\n])'")
_RUST_RAW = re.compile(r'b?r(#*)"')

SYNTAX = {
    "c": Syntax(line=("//",), block=(("/*", "*/"),), strings=('"',), char=_C_CHAR),
    "rust": Syntax(
        line=("//",), block=(("/*", "*/"),), nested_block=True, strings=('"',), char=_RUST_CHAR, rust_raw=True
    ),
    "python": Syntax(line=("#",), strings=('"""', "'''", '"', "'")),
    "gdscript": Syntax(line=("#",), strings=('"""', "'''", '"', "'")),
}


def _blank(text: str) -> str:
    return "".join(c if c == "\n" else " " for c in text)


def strip(text: str, language: str) -> str:
    if language == "none":
        return text
    syn = SYNTAX[language]
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        # Block comments (Rust's nest).
        opened = next(((o, c) for o, c in syn.block if text.startswith(o, i)), None)
        if opened:
            o, c = opened
            depth, j = 1, i + len(o)
            while j < n and depth:
                if syn.nested_block and text.startswith(o, j):
                    depth, j = depth + 1, j + len(o)
                elif text.startswith(c, j):
                    depth, j = depth - 1, j + len(c)
                else:
                    j += 1
            out.append(_blank(text[i:j]))
            i = j
            continue
        if any(text.startswith(lc, i) for lc in syn.line):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(_blank(text[i:j]))
            i = j
            continue
        if syn.rust_raw and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            m = _RUST_RAW.match(text, i)
            if m:
                close = '"' + m.group(1)
                j = text.find(close, m.end())
                j = n if j < 0 else j + len(close)
                out.append(m.group(0) + _blank(text[m.end() : j - len(close)]) + text[j - len(close) : j])
                i = j
                continue
        if syn.char is not None and text[i] == "'":
            m = syn.char.match(text, i)
            if m:
                out.append("'" + _blank(m.group(0)[1:-1]) + "'")
                i = m.end()
                continue
        delim = next((d for d in syn.strings if text.startswith(d, i)), None)
        if delim:
            j = i + len(delim)
            while j < n and not text.startswith(delim, j):
                if text[j] == "\\":
                    j += 1
                elif text[j] == "\n" and len(delim) == 1:
                    break  # unterminated single-line string: stop at the line end
                j += 1
            end = min(j + len(delim), n) if text.startswith(delim, j) else j
            inner_end = end - len(delim) if text.startswith(delim, j) else end
            out.append(delim + _blank(text[i + len(delim) : inner_end]) + text[inner_end:end])
            i = end
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def skip_items(code: str, markers: list[re.Pattern[str]]) -> str:
    """Blank each item a marker introduces, in already-stripped brace-language code:
    from the marker to the end of the first balanced `{...}` after it, or to a `;`
    met first (a bodiless item). `#[cfg(test)]` drops a Rust test module or item;
    `@Test` a Java test. Line and column numbers are preserved."""
    if not markers:
        return code
    spans: list[tuple[int, int]] = []
    for marker in markers:
        for m in marker.finditer(code):
            i, depth, n = m.end(), 0, len(code)
            while i < n:
                c = code[i]
                if c == ";" and depth == 0:
                    i += 1
                    break
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            spans.append((m.start(), i))
    out, last = [], 0
    for start, end in sorted(spans):
        if end <= last:
            continue
        start = max(start, last)
        out.append(code[last:start])
        out.append(_blank(code[start:end]))
        last = end
    out.append(code[last:])
    return "".join(out)
