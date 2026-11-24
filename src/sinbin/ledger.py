"""The ledger: what each over-the-limit site may still weigh, and nothing more.

Plain text, one line per `(site, key)`, sorted, so a diff shows exactly which sites
got better (`-` lines, or a smaller number) or were let in (`+` lines, or a bigger
number):

    # sinbin ledger: survivors of rule `deny-float` (deny-float.toml).
    # REMOVE-ONLY. Fix a violation, then lower its line with `sinbin tighten`.
    # Never raise or add lines by hand: that needs `sinbin rebaseline --reason`.
    # rebaseline 2026-11-08 (+3 -0): initial baseline
    2 src/app/money.py :: def discount(price: float) -> float:
    1 src/app/tax.py :: RATE: float = 0.0825

A line is `<value> <site>` or `<value> <site> :: <key>`. The value is the summed
weight of the site's violations: an occurrence count for a deny rule, a size for a
measured ceiling. The site is a path unless the rule groups (per crate, per target).
The key is the checker's location-stable identity; never a line number.

The `# rebaseline` lines are the ledger's growth history. They are kept forever and
in order; every other comment line is regenerated.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

SEP = " :: "
SUFFIX = ".sinbin"
REBASELINE = "# rebaseline "

Entry = tuple[str, str]

_LINE = re.compile(r"^(\d+) (\S.*)$")


class LedgerError(ValueError):
    pass


@dataclass
class Ledger:
    entries: dict[Entry, int] = field(default_factory=dict)
    rebaselines: list[str] = field(default_factory=list)

    def total(self) -> int:
        return sum(self.entries.values())


def format_entry(entry: Entry) -> str:
    site, key = entry
    if SEP in site or "\n" in site or not site.strip() or site != site.strip():
        raise LedgerError(f"site cannot be recorded in a ledger: {site!r}")
    return f"{site}{SEP}{key}" if key else site


def parse_entry(text: str) -> Entry:
    site, sep, key = text.partition(SEP)
    return (site, key if sep else "")


def parse(text: str) -> Ledger:
    ledger = Ledger()
    for n, line in enumerate(text.splitlines(), start=1):
        if line.startswith(REBASELINE):
            ledger.rebaselines.append(line)
        elif line.startswith("#") or not line.strip():
            continue
        else:
            m = _LINE.match(line)
            if not m or line != line.rstrip():
                raise LedgerError(f"line {n}: not `<value> <site>[ :: <key>]`: {line!r}")
            entry = parse_entry(m.group(2))
            if entry in ledger.entries:
                raise LedgerError(f"line {n}: duplicate entry {m.group(2)!r}")
            ledger.entries[entry] = int(m.group(1))
    return ledger


def header(rule_id: str, rule_name: str) -> list[str]:
    return [
        f"# sinbin ledger: survivors of rule `{rule_id}` ({rule_name}).",
        "# REMOVE-ONLY. Fix a violation, then lower its line with `sinbin tighten`.",
        "# Never raise or add lines by hand: that needs `sinbin rebaseline --reason`.",
    ]


def render(ledger: Ledger, rule_id: str, rule_name: str) -> str:
    lines = header(rule_id, rule_name) + list(ledger.rebaselines)
    lines += [f"{n} {format_entry(e)}" for e, n in sorted(ledger.entries.items()) if n > 0]
    return "\n".join(lines) + "\n"


def from_entries(entries: Mapping[Entry, int], rebaselines: list[str] | None = None) -> Ledger:
    return Ledger(entries={e: n for e, n in entries.items() if n > 0}, rebaselines=list(rebaselines or []))
