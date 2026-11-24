"""A sinbin rule: what is counted (the check), where (the scope), how sites are
named (the site), and how much is tolerated without a ledger entry (the limit).

One rule per TOML (or JSON) file, read with the standard library and validated
here. Its ledger sits beside it: `no-init-py.toml` pairs with `no-init-py.sinbin`.

    id = "no-init-py"
    summary = "No __init__.py: rely on PEP 420 namespace packages."
    help = "Delete the file; Bazel puts each py_library on its own sys.path entry."

    [scope]
    include = ["projects/**/__init__.py", "tools/**/__init__.py"]

    [check]
    kind = "path"

Scope patterns are gitignore-style and match paths relative to the root (the repo).
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sinbin.ledger import SUFFIX as LEDGER_SUFFIX

RULE_SUFFIXES = (".toml", ".json")


def _compiles(pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"pattern does not compile: {e}") from e
    return pattern


Pattern = Annotated[str, Field(min_length=1)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Scope(_Model):
    """Which files the rule looks at. A file is in scope if it matches `include` and
    does not match `exclude` (both gitignore-style, relative to the root)."""

    include: tuple[str, ...] = ("**",)
    exclude: tuple[str, ...] = ()


class Site(_Model):
    """How a file's violations are bucketed in the ledger. By default the site is the
    file's path. With `pattern`, a path it matches (`re.search`) is bucketed under
    the first capture group (or the whole match): `^packages/([^/]+)/` counts per
    crate rather than per file. Paths it doesn't match keep their own path."""

    pattern: str | None = None

    @field_validator("pattern")
    @classmethod
    def _ok(cls, pattern: str | None) -> str | None:
        return None if pattern is None else _compiles(pattern)

    def of(self, path: str) -> str:
        if self.pattern is None:
            return path
        m = re.search(self.pattern, path)
        if not m:
            return path
        return m.group(1) if m.re.groups else m.group(0)


class PathCheck(_Model):
    """Every in-scope file is itself a violation (e.g. `__init__.py`, `*.pyc`). Narrow
    the files with the scope."""

    kind: Literal["path"]


class RegexCheck(_Model):
    """Every match of `pattern` in an in-scope file is a violation, worth 1.

    `strip` blanks comments and string literals before matching (`c`, `rust`,
    `python`, `gdscript`), so a commented-out `float` doesn't count. Lines and
    columns are preserved; `key = "line"` still shows the original text.

    `skip` lists marker patterns whose item is dropped before matching: from the
    marker to the end of the next balanced `{...}` (or a `;` met first). For brace
    languages: `'#\\[cfg\\(test\\)\\]'` drops Rust test modules and items.

    `multiline` matches over the whole (stripped) file instead of line by line.

    `key` picks what identifies the violation in the ledger (never a line number):

    - `file` (the default): nothing, so the ledger holds one count per site. The
      most stable choice: the count moves only when violations come or go.
    - `line`: the matched line, whitespace-collapsed. Survives edits elsewhere in
      the file; re-keys only when that line itself changes.
    - `match`: just the matched text. Coarser: survives edits to the line too.
    - `context`: the nearest line at or above the match that matches `context`
      (its first capture group, or the whole match): e.g. the enclosing function,
      with `context = '^\\s*(?:pub\\s+)?fn\\s+(\\w+)'`. `<top>` if there is none.
    """

    kind: Literal["regex"]
    pattern: Pattern
    key: Literal["file", "line", "match", "context"] = "file"
    context: str | None = None
    strip: Literal["none", "c", "rust", "python", "gdscript"] = "none"
    skip: tuple[str, ...] = ()
    multiline: bool = False

    @field_validator("pattern", "context")
    @classmethod
    def _ok(cls, pattern: str | None) -> str | None:
        return None if pattern is None else _compiles(pattern)

    @field_validator("skip")
    @classmethod
    def _skips_ok(cls, skip: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_compiles(p) for p in skip)

    @model_validator(mode="after")
    def _context_needs_pattern(self):
        if self.key == "context" and not self.context:
            raise ValueError('key = "context" needs a `context` pattern')
        return self


class CommandCheck(_Model):
    """Run an external checker over the in-scope files.

    `argv` is run from the root with the in-scope paths appended. It prints one JSON
    object per violation on stdout:

        {"path": ..., "key": ..., "line": ..., "value": ..., "site": ...}

    Only `path` (or `site`) is required. `value` (default 1) is what the violation
    weighs: values at one (site, key) add up, so a checker can emit a measurement
    (a module's LOC, a benchmark's retired instructions) as one item. `site`
    overrides the rule's site naming (e.g. a Bazel label). `line` is only for
    display. Exit codes outside `ok_exit` are a checker failure, not a violation.
    With `pass_files = false`, the checker gets no paths and finds its own subject
    (e.g. it runs a benchmark).
    """

    kind: Literal["command"]
    argv: Annotated[tuple[str, ...], Field(min_length=1)]
    ok_exit: tuple[int, ...] = (0,)
    pass_files: bool = True


class PythonCheck(_Model):
    """Call `module:function(files=..., root=..., options=...)` from the Python path.

    It returns an iterable of `sinbin.checkers.Violation` (or mappings with the
    command checker's fields). The pluggable escape hatch for checks a regex can't
    express: AST walks, import-graph limits, architecture rules, measurements.
    """

    kind: Literal["python"]
    entrypoint: Annotated[str, Field(pattern=r"^[\w.]+:[\w.]+$")]
    options: dict[str, Any] = {}


Check = Annotated[Union[PathCheck, RegexCheck, CommandCheck, PythonCheck], Field(discriminator="kind")]


class Rule(_Model):
    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
    summary: str
    help: str = ""
    scope: Scope = Scope()
    site: Site = Site()
    # What any (site, key) may weigh without a ledger entry. 0 for a deny rule; a
    # size limit (e.g. 1200 LOC per module) for a ceiling, where the ledger only
    # holds the sites already over it, each frozen at its size.
    limit: Annotated[int, Field(ge=0)] = 0
    # `retire`: once nothing is over the limit and the ledger is empty, the check
    # fails and says to delete the rule. For count-down ratchets whose zero means
    # the work is done, not for standing deny rules.
    at_zero: Literal["keep", "retire"] = "keep"
    check: Check


@dataclass(frozen=True)
class RuleFile:
    """A loaded rule and where it and its ledger live on disk."""

    rule: Rule
    path: Path
    ledger_path: Path


def default_ledger_path(rule_path: Path) -> Path:
    for suffix in RULE_SUFFIXES:
        if rule_path.name.endswith(suffix):
            return rule_path.with_name(rule_path.name[: -len(suffix)] + LEDGER_SUFFIX)
    return rule_path.with_name(rule_path.name + LEDGER_SUFFIX)


def _read(path: Path) -> object:
    text = path.read_text()
    if path.suffix == ".json":
        return json.loads(text)
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: {e}") from e


def load_rule(path: Path, ledger_path: Path | None = None) -> RuleFile:
    """Load and validate a rule file. Raises `ValueError` (incl. pydantic's
    `ValidationError`) on a malformed rule, `FileNotFoundError` if absent."""
    rule = Rule.model_validate(_read(path))
    return RuleFile(rule=rule, path=path, ledger_path=ledger_path or default_ledger_path(path))
