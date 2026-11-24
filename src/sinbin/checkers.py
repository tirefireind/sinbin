"""Checkers: turn a rule's check plus the in-scope files into violations.

A violation weighs `value` (1 for an occurrence; a size for a measurement) at a
`(site, key)`. That pair is what the ledger records, with the summed value. `line`
rides along for humans and never reaches the ledger, so unrelated edits that
shift code up or down don't churn it.
"""

from __future__ import annotations

import bisect
import hashlib
import importlib
import json
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from sinbin.rule import Check, CommandCheck, PathCheck, PythonCheck, RegexCheck, Site
from sinbin.strip import skip_items, strip

# Keys longer than this are cut, and end in a digest of the whole key so two long
# keys sharing a prefix stay distinct entries.
MAX_KEY = 200
_DIGEST = 8

# Bytes sniffed for a NUL to decide a file is binary and skip it.
_SNIFF = 8192


class CheckerError(RuntimeError):
    """The checker itself failed (bad output, crash), as opposed to finding violations."""


@dataclass(frozen=True)
class Violation:
    path: str
    key: str = ""
    line: int | None = None
    value: int = 1
    # Where the ledger counts it; defaults to the rule's site naming of `path`.
    site: str | None = None

    @property
    def entry(self) -> tuple[str, str]:
        return (self.site or self.path, self.key)

    def where(self) -> str:
        return f"{self.path}:{self.line}" if self.line else self.path

    def sort_key(self) -> tuple:
        return (self.site or self.path, self.key, self.path, self.line or 0)


def normalize_key(text: str) -> str:
    key = " ".join(text.split())
    if len(key) <= MAX_KEY:
        return key
    digest = hashlib.sha1(key.encode()).hexdigest()[:_DIGEST]
    return f"{key[: MAX_KEY - _DIGEST - 5].rstrip()} ...#{digest}"


def run(check: Check, files: Sequence[str], root: Path, site: Site | None = None) -> list[Violation]:
    if isinstance(check, PathCheck):
        found: Iterable[Violation] = (Violation(path=f) for f in files)
    elif isinstance(check, RegexCheck):
        found = _regex(check, files, root)
    elif isinstance(check, CommandCheck):
        found = _command(check, files, root)
    elif isinstance(check, PythonCheck):
        found = _python(check, files, root)
    else:  # pragma: no cover - the discriminated union is exhaustive
        raise TypeError(f"unknown check {check!r}")
    site = site or Site()
    out = [v if v.site else replace(v, site=site.of(v.path)) for v in found]
    return sorted(out, key=Violation.sort_key)


def _read_text(path: Path) -> str | None:
    data = path.read_bytes()
    if b"\0" in data[:_SNIFF]:
        return None
    return data.decode("utf-8", errors="replace")


def _regex(check: RegexCheck, files: Sequence[str], root: Path) -> Iterable[Violation]:
    pattern = re.compile(check.pattern, re.MULTILINE if check.multiline else 0)
    context = re.compile(check.context) if check.context else None
    skips = [re.compile(p) for p in check.skip]
    for f in files:
        text = _read_text(root / f)
        if text is None:
            continue
        code = skip_items(strip(text, check.strip), skips)
        lines = text.splitlines()
        code_lines = code.splitlines()
        # The enclosing context for each line: the last context match at or above it.
        ctx: list[str] = []
        if context is not None:
            current = "<top>"
            for cl in code_lines:
                m = context.search(cl)
                if m:
                    current = normalize_key(m.group(1) if m.re.groups else m.group(0))
                ctx.append(current)
        if check.multiline:
            starts = [0]
            for ln in code.splitlines(keepends=True):
                starts.append(starts[-1] + len(ln))
            matches = ((bisect.bisect_right(starts, m.start()) - 1, m) for m in pattern.finditer(code))
        else:
            matches = ((i, m) for i, cl in enumerate(code_lines) for m in pattern.finditer(cl))
        for idx, m in matches:
            if check.key == "line":
                key = normalize_key(lines[idx] if idx < len(lines) else "")
            elif check.key == "match":
                key = normalize_key(m.group(0))
            elif check.key == "context":
                key = ctx[idx] if idx < len(ctx) else "<top>"
            else:
                key = ""
            yield Violation(path=f, key=key, line=idx + 1)


def _coerce(item: object, origin: str) -> Violation:
    if isinstance(item, Violation):
        v = item
    elif isinstance(item, Mapping) and isinstance(item.get("path") or item.get("site"), str):
        line, value, site = item.get("line"), item.get("value", 1), item.get("site")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise CheckerError(f"{origin}: value must be a non-negative integer: {item!r}")
        v = Violation(
            path=item.get("path") or item["site"],
            key=str(item.get("key") or ""),
            line=line if isinstance(line, int) else None,
            value=value,
            site=site if isinstance(site, str) and site else None,
        )
    else:
        raise CheckerError(f"{origin}: not a violation: {item!r}")
    for name in ("path", "site"):
        s = getattr(v, name)
        if s is not None and (not s or "\n" in s):
            raise CheckerError(f"{origin}: bad {name} {s!r}")
    return replace(v, key=normalize_key(v.key))


def _command(check: CommandCheck, files: Sequence[str], root: Path) -> Iterable[Violation]:
    if check.pass_files and not files:
        return
    argv = [*check.argv, *(files if check.pass_files else ())]
    try:
        proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, check=False)
    except OSError as e:
        raise CheckerError(f"could not run {check.argv[0]!r}: {e}") from e
    if proc.returncode not in check.ok_exit:
        raise CheckerError(f"{check.argv[0]!r} exited {proc.returncode}:\n{proc.stderr.strip()}")
    for n, raw in enumerate(proc.stdout.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError as e:
            raise CheckerError(f"{check.argv[0]!r} stdout line {n} is not JSON: {raw!r}") from e
        yield _coerce(item, f"{check.argv[0]!r} stdout line {n}")


def _python(check: PythonCheck, files: Sequence[str], root: Path) -> Iterable[Violation]:
    module, _, attr = check.entrypoint.partition(":")
    try:
        fn = importlib.import_module(module)
        for part in attr.split("."):
            fn = getattr(fn, part)
    except (ImportError, AttributeError) as e:
        raise CheckerError(f"cannot load {check.entrypoint}: {e}") from e
    for item in fn(files=list(files), root=root, options=dict(check.options)):
        yield _coerce(item, check.entrypoint)
