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
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

from sinbin.ledger import SUFFIX as LEDGER_SUFFIX

RULE_SUFFIXES = (".toml", ".json")


class RuleError(ValueError):
    """A rule file that cannot be used, and which field says why."""


def _compiles(where: str, pattern: str) -> str:
    try:
        re.compile(pattern)
    except re.error as e:
        raise RuleError(f"{where}: pattern does not compile: {e}") from e
    return pattern


def _text(where: str, value: Any, *, empty: bool = True) -> str:
    if not isinstance(value, str) or (not empty and not value):
        raise RuleError(f"{where}: expected {'a string' if empty else 'a non-empty string'}")
    return value


def _texts(where: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise RuleError(f"{where}: expected a list of strings")
    return tuple(value)


def _flag(where: str, value: Any) -> bool:
    if type(value) is not bool:
        raise RuleError(f"{where}: expected true or false")
    return value


def _choice(where: str, value: Any, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise RuleError(f"{where}: expected one of {', '.join(choices)}; got {value!r}")
    return value


def _table(where: str, value: Any, cls: type) -> dict[str, Any]:
    """A TOML table for `cls`: a mapping naming only `cls`'s fields."""
    if not isinstance(value, Mapping):
        raise RuleError(f"{where}: expected a table")
    unknown = sorted(set(value) - {f.name for f in fields(cls)})
    if unknown:
        raise RuleError(f"{where}: unknown field(s) {', '.join(unknown)}")
    return dict(value)


@dataclass(frozen=True)
class Scope:
    """Which files the rule looks at. A file is in scope if it matches `include` and
    does not match `exclude` (both gitignore-style, relative to the root)."""

    include: tuple[str, ...] = ("**",)
    exclude: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: Any, where: str = "scope") -> Scope:
        raw = _table(where, value, cls)
        return cls(**{name: _texts(f"{where}.{name}", item) for name, item in raw.items()})


@dataclass(frozen=True)
class Site:
    """How a file's violations are bucketed in the ledger. By default the site is the
    file's path. With `pattern`, a path it matches (`re.search`) is bucketed under
    the first capture group (or the whole match): `^packages/([^/]+)/` counts per
    crate rather than per file. Paths it doesn't match keep their own path."""

    pattern: str | None = None

    @classmethod
    def parse(cls, value: Any, where: str = "site") -> Site:
        raw = _table(where, value, cls)
        pattern = raw.get("pattern")
        return cls(pattern=None if pattern is None else _compiles(f"{where}.pattern", _text(f"{where}.pattern", pattern)))

    def of(self, path: str) -> str:
        if self.pattern is None:
            return path
        m = re.search(self.pattern, path)
        if not m:
            return path
        return m.group(1) if m.re.groups else m.group(0)


@dataclass(frozen=True)
class PathCheck:
    """Every in-scope file is itself a violation (e.g. `__init__.py`, `*.pyc`). Narrow
    the files with the scope."""

    kind: str = "path"

    @classmethod
    def parse(cls, raw: dict[str, Any], where: str) -> PathCheck:
        return cls()


@dataclass(frozen=True)
class RegexCheck:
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

    kind: str = "regex"
    pattern: str = ""
    key: str = "file"
    context: str | None = None
    strip: str = "none"
    skip: tuple[str, ...] = ()
    multiline: bool = False

    @classmethod
    def parse(cls, raw: dict[str, Any], where: str) -> RegexCheck:
        if "pattern" not in raw:
            raise RuleError(f"{where}.pattern: required")
        check = cls(
            pattern=_compiles(f"{where}.pattern", _text(f"{where}.pattern", raw["pattern"], empty=False)),
            key=_choice(f"{where}.key", raw.get("key", "file"), ("file", "line", "match", "context")),
            context=(None if raw.get("context") is None else
                     _compiles(f"{where}.context", _text(f"{where}.context", raw["context"]))),
            strip=_choice(f"{where}.strip", raw.get("strip", "none"), ("none", "c", "rust", "python", "gdscript")),
            skip=tuple(_compiles(f"{where}.skip", p) for p in _texts(f"{where}.skip", raw.get("skip", ()))),
            multiline=_flag(f"{where}.multiline", raw.get("multiline", False)),
        )
        if check.key == "context" and not check.context:
            raise RuleError(f'{where}: key = "context" needs a `context` pattern')
        return check


@dataclass(frozen=True)
class CommandCheck:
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

    kind: str = "command"
    argv: tuple[str, ...] = ()
    ok_exit: tuple[int, ...] = (0,)
    pass_files: bool = True

    @classmethod
    def parse(cls, raw: dict[str, Any], where: str) -> CommandCheck:
        argv = _texts(f"{where}.argv", raw.get("argv", ()))
        if not argv:
            raise RuleError(f"{where}.argv: required, and names at least the program")
        ok_exit = raw.get("ok_exit", (0,))
        if not isinstance(ok_exit, (list, tuple)) or not all(type(code) is int for code in ok_exit):
            raise RuleError(f"{where}.ok_exit: expected a list of exit codes")
        return cls(argv=argv, ok_exit=tuple(ok_exit), pass_files=_flag(f"{where}.pass_files", raw.get("pass_files", True)))


@dataclass(frozen=True)
class PythonCheck:
    """Call `module:function(files=..., root=..., options=...)` from the Python path.

    It returns an iterable of `sinbin.checkers.Violation` (or mappings with the
    command checker's fields). The pluggable escape hatch for checks a regex can't
    express: AST walks, import-graph limits, architecture rules, measurements.
    """

    kind: str = "python"
    entrypoint: str = ""
    options: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any], where: str) -> PythonCheck:
        entrypoint = _text(f"{where}.entrypoint", raw.get("entrypoint"))
        if not re.fullmatch(r"[\w.]+:[\w.]+", entrypoint):
            raise RuleError(f"{where}.entrypoint: expected module:function")
        options = raw.get("options", {})
        if not isinstance(options, Mapping):
            raise RuleError(f"{where}.options: expected a table")
        return cls(entrypoint=entrypoint, options=dict(options))


Check = PathCheck | RegexCheck | CommandCheck | PythonCheck
_CHECKS: dict[str, type] = {"path": PathCheck, "regex": RegexCheck, "command": CommandCheck, "python": PythonCheck}


@dataclass(frozen=True)
class Rule:
    id: str
    summary: str
    check: Check
    help: str = ""
    scope: Scope = Scope()
    site: Site = Site()
    # What any (site, key) may weigh without a ledger entry. 0 for a deny rule; a
    # size limit (e.g. 1200 LOC per module) for a ceiling, where the ledger only
    # holds the sites already over it, each frozen at its size.
    limit: int = 0
    # `retire`: once nothing is over the limit and the ledger is empty, the check
    # fails and says to delete the rule. For count-down ratchets whose zero means
    # the work is done, not for standing deny rules.
    at_zero: str = "keep"

    @classmethod
    def parse(cls, value: Any) -> Rule:
        """Every problem with the rule at once, as pydantic used to report them."""
        raw = _table("rule", value, cls)
        problems: list[str] = []

        def field_(name: str, parse: Any) -> Any:
            try:
                return parse()
            except RuleError as e:
                problems.append(str(e))
                return None

        for name in ("id", "summary", "check"):
            if name not in raw:
                problems.append(f"{name}: required")

        def rule_id() -> str:
            value = _text("id", raw["id"])
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", value):
                raise RuleError(f"id: expected lowercase letters, digits and dashes; got {value!r}")
            return value

        def check() -> Check:
            table = raw["check"]
            if not isinstance(table, Mapping) or "kind" not in table:
                raise RuleError("check: expected a table with a `kind`")
            kind = _choice("check.kind", table["kind"], tuple(_CHECKS))
            return _CHECKS[kind].parse(_table("check", table, _CHECKS[kind]), "check")

        def limit() -> int:
            value = raw.get("limit", 0)
            if type(value) is not int or value < 0:
                raise RuleError("limit: expected an integer of at least 0")
            return value

        parsed = {
            "id": field_("id", rule_id) if "id" in raw else None,
            "summary": field_("summary", lambda: _text("summary", raw["summary"])) if "summary" in raw else None,
            "check": field_("check", check) if "check" in raw else None,
            "help": field_("help", lambda: _text("help", raw.get("help", ""))),
            "scope": field_("scope", lambda: Scope.parse(raw.get("scope", {}))),
            "site": field_("site", lambda: Site.parse(raw.get("site", {}))),
            "limit": field_("limit", limit),
            "at_zero": field_("at_zero", lambda: _choice("at_zero", raw.get("at_zero", "keep"), ("keep", "retire"))),
        }
        if problems:
            raise RuleError("; ".join(problems))
        return cls(**parsed)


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
    """Load and validate a rule file. Raises `ValueError` (a `RuleError` naming the
    field) on a malformed rule, `FileNotFoundError` if absent."""
    try:
        rule = Rule.parse(_read(path))
    except RuleError as e:
        raise RuleError(f"{path}: {e}") from e
    return RuleFile(rule=rule, path=path, ledger_path=ledger_path or default_ledger_path(path))
