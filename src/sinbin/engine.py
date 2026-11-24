"""Compare what a rule finds now against what its ledger tolerates.

Each `(site, key)` found now weighs `have` (its violations' summed values). It is
allowed `ledger[entry]` if the ledger lists it, else the rule's `limit`. Then:

- `have > allowed` is OVER: the check fails, fix it;
- a ledger entry with `have < allowed` is STALE (some were fixed, but the ledger
  still tolerates them): the check fails until it is lowered, so the ledger can
  only shrink. So is an entry the limit alone would now cover;
- `tighten` lowers every entry to `min(ledger, have)` and drops what the limit
  covers (never raises or adds);
- `rebaseline` rewrites it to exactly what is over the limit now (or only the named
  entries), and records why.

Over and retired fail for a person to act on. Stale and non-canonical are what
`tighten` repairs, so CI can fix them itself.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pathspec

from sinbin import checkers, ledger
from sinbin.checkers import Violation
from sinbin.ledger import Entry
from sinbin.rule import RULE_SUFFIXES, RuleFile, Scope

# Never descended into when walking a tree that isn't a git checkout.
_SKIP_DIRS = {".git", ".hg", ".jj", ".tmp", "node_modules", "__pycache__"}

# midden caps an annotation's value at 64 KiB; leave room for the envelope.
MIDDEN_VALUE_BUDGET = 60 * 1024


class LedgerMissing(FileNotFoundError):
    pass


def discover(root: Path, patterns: Sequence[str] = ()) -> list[str]:
    """Every file under `root`, relative to it: git's view (tracked plus untracked,
    minus ignored) in a checkout, otherwise a plain walk."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *patterns],
            cwd=root,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("bazel-")]
            rel = Path(dirpath).relative_to(root)
            files.extend((rel / f).as_posix() for f in filenames)
        if patterns:
            files = in_scope(Scope(include=tuple(patterns)), files)
        return sorted(files)
    # A tracked file deleted in the working tree is still in the index.
    names = {n.decode() for n in out.split(b"\0") if n}
    return sorted(n for n in names if (root / n).is_file())


def rule_for(ledger_path: Path) -> Path:
    """The rule beside a ledger: `x.sinbin` pairs with `x.toml` or `x.json`."""
    stem = ledger_path.name[: -len(ledger.SUFFIX)]
    for suffix in RULE_SUFFIXES:
        rule = ledger_path.with_name(stem + suffix)
        if rule.exists():
            return rule
    raise ValueError(f"{ledger_path} has no rule beside it ({' or '.join(stem + s for s in RULE_SUFFIXES)})")


def all_rules(root: Path) -> list[Path]:
    """Every rule in the checkout with a ledger beside it."""
    return [rule_for(root / f) for f in discover(root, ["*" + ledger.SUFFIX])]


def in_scope(scope: Scope, files: Sequence[str]) -> list[str]:
    include = pathspec.GitIgnoreSpec.from_lines(scope.include)
    exclude = pathspec.GitIgnoreSpec.from_lines(scope.exclude)
    return [f for f in files if include.match_file(f) and not exclude.match_file(f)]


def scan(rule_file: RuleFile, root: Path, files: Sequence[str] | None = None) -> list[Violation]:
    rule = rule_file.rule
    scoped = in_scope(rule.scope, discover(root) if files is None else sorted(set(files)))
    return checkers.run(rule.check, scoped, root, rule.site)


def weigh(violations: Sequence[Violation]) -> dict[Entry, int]:
    found: dict[Entry, int] = {}
    for v in violations:
        found[v.entry] = found.get(v.entry, 0) + v.value
    return found


@dataclass
class Result:
    rule_file: RuleFile
    current: list[Violation]
    ledger: ledger.Ledger
    # On-disk ledger text equals its canonical rendering (sorted, generated header).
    canonical: bool

    @property
    def limit(self) -> int:
        return self.rule_file.rule.limit

    @property
    def found(self) -> dict[Entry, int]:
        return weigh(self.current)

    def allowed(self, entry: Entry) -> int:
        return self.ledger.entries.get(entry, self.limit)

    @property
    def over(self) -> dict[Entry, tuple[int, int]]:
        """(have, allowed) for every entry weighing more than it may."""
        return {e: (n, self.allowed(e)) for e, n in sorted(self.found.items()) if n > self.allowed(e)}

    @property
    def stale(self) -> dict[Entry, tuple[int, int]]:
        """(have, listed) for every ledger entry that should be lowered or dropped."""
        found = self.found
        return {
            e: (found.get(e, 0), n)
            for e, n in sorted(self.ledger.entries.items())
            if found.get(e, 0) < n or n <= self.limit
        }

    def over_violations(self) -> list[Violation]:
        """Every violation at an over entry. Which of them are 'new' can't be told
        apart, so all are shown."""
        over = self.over
        return [v for v in self.current if v.entry in over]

    @property
    def retire(self) -> bool:
        """A count-down ratchet that reached zero: the rule itself should go."""
        return self.rule_file.rule.at_zero == "retire" and not self.ledger.entries and not self.over

    @property
    def needs_person(self) -> bool:
        """Something only a person can resolve: a violation to fix, or a rule to delete."""
        return bool(self.over) or self.retire

    @property
    def ok(self) -> bool:
        return not self.needs_person and not self.stale and self.canonical


def read_ledger(rule_file: RuleFile) -> tuple[ledger.Ledger, str]:
    try:
        text = rule_file.ledger_path.read_text()
    except FileNotFoundError as e:
        raise LedgerMissing(str(rule_file.ledger_path)) from e
    return ledger.parse(text), text


def render(rule_file: RuleFile, led: ledger.Ledger) -> str:
    return ledger.render(led, rule_file.rule.id, rule_file.path.name)


def evaluate(rule_file: RuleFile, root: Path, files: Sequence[str] | None = None) -> Result:
    led, text = read_ledger(rule_file)
    current = scan(rule_file, root, files)
    return Result(rule_file=rule_file, current=current, ledger=led, canonical=text == render(rule_file, led))


def tightened(result: Result) -> dict[Entry, int]:
    found = result.found
    entries = {e: min(n, found.get(e, 0)) for e, n in result.ledger.entries.items()}
    return {e: n for e, n in entries.items() if n > result.limit}


def tighten(result: Result) -> int:
    """Lower the ledger to what still violates. Never raises or adds an entry.
    Returns how much weight was dropped."""
    entries = tightened(result)
    led = ledger.from_entries(entries, result.ledger.rebaselines)
    result.rule_file.ledger_path.write_text(render(result.rule_file, led))
    return result.ledger.total() - led.total()


def _delta(before: dict[Entry, int], after: dict[Entry, int]) -> tuple[int, int]:
    up = sum(max(0, n - before.get(e, 0)) for e, n in after.items())
    down = sum(max(0, n - after.get(e, 0)) for e, n in before.items())
    return up, down


def _selects(only: str, entry: Entry) -> bool:
    """`SITE :: KEY` names one entry; a bare `SITE` names every entry at that site."""
    site, key = ledger.parse_entry(only)
    return entry == (site, key) if ledger.SEP in only else entry[0] == site


def rebaseline(
    rule_file: RuleFile,
    root: Path,
    reason: str,
    files: Sequence[str] | None = None,
    today: datetime.date | None = None,
    only: Sequence[str] = (),
) -> dict[Entry, tuple[int, int]]:
    """Rewrite the ledger to what is over the limit now, recording the reason. The
    only way a ledger grows.

    With `only` (`SITE` or `SITE :: KEY`), just those entries are reset; everything
    else keeps its ledger value, so admitting one exception doesn't also admit
    whatever else happens to be over. Returns entry -> (was, now) for every entry
    that moved."""
    reason = " ".join(reason.split())
    if not reason:
        raise ValueError("a rebaseline needs a reason")
    try:
        old, _ = read_ledger(rule_file)
    except LedgerMissing:
        old = ledger.Ledger()
    found = weigh(scan(rule_file, root, files))
    over = {e: n for e, n in found.items() if n > rule_file.rule.limit}
    if only:
        known = set(found) | set(old.entries)
        if missing := [o for o in only if not any(_selects(o, e) for e in known)]:
            raise ValueError(f"--only names nothing found or listed: {', '.join(missing)}")
        picked = {e for e in set(over) | set(old.entries) if any(_selects(o, e) for o in only)}
        entries = {e: n for e, n in old.entries.items() if e not in picked}
        entries.update({e: over[e] for e in picked if e in over})
    else:
        entries = over
    up, down = _delta(old.entries, entries)
    stamp = (today or datetime.date.today()).isoformat()
    note = f"{ledger.REBASELINE}{stamp} (+{up} -{down}): {reason}"
    led = ledger.from_entries(entries, [*old.rebaselines, note])
    rule_file.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    rule_file.ledger_path.write_text(render(rule_file, led))
    moved = {e: (old.entries.get(e, 0), entries.get(e, 0)) for e in set(old.entries) | set(entries)}
    return {e: (a, b) for e, (a, b) in sorted(moved.items()) if a != b}


# `(+raised -lowered)` in a rebaseline note: what that rebaseline declared.
_DECLARED = re.compile(r"^# rebaseline \S+ \(\+(\d+) -\d+\)")


@dataclass
class Audit:
    """How a ledger changed relative to a base revision."""

    # entry -> (before, after) for every entry that was added or raised.
    raised: dict[Entry, tuple[int, int]]
    lowered: dict[Entry, tuple[int, int]]
    new_rebaselines: list[str]

    @property
    def grown(self) -> int:
        return sum(after - before for before, after in self.raised.values())

    @property
    def declared(self) -> int:
        """The growth the new rebaseline notes account for."""
        return sum(int(m.group(1)) for n in self.new_rebaselines if (m := _DECLARED.match(n)))

    @property
    def ok(self) -> bool:
        """Only rebaselines raise entries and tightens only lower them, so a ledger
        can't have grown by more than its new notes declare unless it was hand-edited."""
        return self.grown <= self.declared


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)


def merge_base(root: Path, base: str) -> str:
    """Where this checkout left `base`: what the ledgers are audited against."""
    if _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode != 0:
        raise ValueError(f"no such revision: {base}")
    proc = _git(root, "merge-base", base, "HEAD")
    if proc.returncode != 0:
        raise ValueError(f"{base} and HEAD share no history (a shallow clone? fetch with --unshallow)")
    return proc.stdout.strip()


def changed_ledgers(root: Path, base: str) -> list[Path]:
    """Every ledger that exists now and differs from `base` (a revision)."""
    spec = "*" + ledger.SUFFIX
    changed = _git(root, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AM", base, "--", spec)
    untracked = _git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", spec)
    if changed.returncode or untracked.returncode:
        raise ValueError(
            f"cannot list ledgers changed since {base}: {changed.stderr.strip() or untracked.stderr.strip()}"
        )
    names = {n for n in (changed.stdout + untracked.stdout).split("\0") if n}
    return [root / n for n in sorted(names)]


def audit(ledger_path: Path, root: Path, base: str) -> Audit:
    """Compare a ledger with its contents at `base` (a revision; pass a merge-base,
    see `merge_base`)."""
    path, top = Path(os.path.abspath(ledger_path)), Path(os.path.abspath(root))
    if not path.is_relative_to(top):
        path, top = ledger_path.resolve(), root.resolve()
    if not path.is_relative_to(top):
        raise ValueError(f"{ledger_path} is outside {root}; audit reads its history from that checkout")
    rel = path.relative_to(top).as_posix()
    # Absent at base means the ledger is new: every entry in it is growth.
    proc = _git(root, "show", f"{base}:{rel}")
    before = ledger.parse(proc.stdout) if proc.returncode == 0 else ledger.Ledger()
    try:
        after = ledger.parse(ledger_path.read_text())
    except FileNotFoundError as e:
        raise LedgerMissing(str(ledger_path)) from e
    b, a = before.entries, after.entries
    # A multiset: a second identical note (same day, same reason) is still new.
    old_notes = Counter(before.rebaselines)
    new_notes = []
    for note in after.rebaselines:
        if old_notes[note]:
            old_notes[note] -= 1
        else:
            new_notes.append(note)
    return Audit(
        raised={e: (b.get(e, 0), n) for e, n in sorted(a.items()) if n > b.get(e, 0)},
        lowered={e: (n, a.get(e, 0)) for e, n in sorted(b.items()) if a.get(e, 0) < n},
        new_rebaselines=new_notes,
    )


def annotation(result: Result) -> dict:
    """The rule's state as one midden annotation (`POST …/commits/{sha}/annotations`).

    kind `sinbin/ratchet@1`, key the rule id, `num` the excess: how far every entry
    is over the limit, summed (what `series` and the timeline plot: the burn-down).
    For a deny rule (limit 0) that is the violation count; for a size ceiling it is
    the overshoot, not the sizes, which would mostly be the limit times the number of
    oversize sites. The value has the per-site breakdown. sinbin doesn't talk to
    midden; CI posts this.

    The breakdown is per `(site, key)` while it fits midden's 64 KiB value cap, then
    per site, then dropped (`detail` says which).
    """
    rule = result.rule_file.rule
    limit = rule.limit
    over_limit = {e: n for e, n in result.found.items() if n > limit}
    value: dict = {
        "rule": rule.id,
        "summary": rule.summary,
        "limit": limit,
        "total": sum(over_limit.values()),
        "excess": sum(n - limit for n in over_limit.values()),
        "sites": len({s for s, _ in over_limit}),
        "allowed": result.ledger.total(),
        "over": sum(n - a for n, a in result.over.values()),
        "stale": sum(listed - have for have, listed in result.stale.values()),
        "ok": result.ok,
    }
    by_entry = {ledger.format_entry(e): n for e, n in sorted(over_limit.items())}
    by_site: dict[str, int] = {}
    for (site, _), n in sorted(over_limit.items()):
        by_site[site] = by_site.get(site, 0) + n
    for detail, breakdown in (("entry", by_entry), ("site", by_site)):
        candidate = {**value, "detail": detail, "counts": breakdown}
        if len(json_bytes(candidate)) <= MIDDEN_VALUE_BUDGET:
            value = candidate
            break
    else:
        value["detail"] = "none"
    return {"kind": "sinbin/ratchet@1", "key": rule.id, "value": value, "num": value["excess"]}


def json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
