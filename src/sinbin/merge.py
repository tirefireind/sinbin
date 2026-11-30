"""Three-way merge of a ledger: sinbin's git merge driver.

Two branches that each tighten or rebaseline the same ledger conflict as text
whenever their lines are adjacent, and two rebaselines always do (both append a
note at the same place). A ledger can't be regenerated from the code to resolve
that: it also records which growth the owner approved. So it is merged from its
three versions, entry by entry. For base `b`, ours `a`, theirs `t`:

- `a == t`: both sides agree;
- both lowered: `min(a, t)`. Two fixes may be the same fix (a cherry-pick, or
  CI tightening both branches), so they aren't added up; if they were distinct,
  the merged ledger is stale and `tighten` lowers it;
- otherwise: `a + t - b`, each side's change applied on top of the other's.

A `# rebaseline` note new on either side is kept (once, if new on both), ours
first. So the merged ledger never grows past either parent by more than the
other side's new notes declare, and `sinbin audit` still holds after a merge or
a rebase.

The driver never sees the code. After a merge `sinbin check` may still find the
ledger stale (`tighten` repairs it) or, where one side fixed what the other side
had just admitted, over (a person looks).

Standard library only, so the driver runs straight from a checkout:

    git config merge.sinbin.driver 'tools/git/sinbin-merge-driver %O %A %B %P'

If any version doesn't parse (conflict debris, a hand-mangled line), it falls
back to git's text merge and its conflict markers.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from sinbin import ledger

_HEADER = re.compile(r"^# sinbin ledger: survivors of rule `(.+)` \((.+)\)\.$", re.M)


def merge_value(b: int, a: int, t: int) -> int:
    if a == t:
        return a
    if a < b and t < b:
        return min(a, t)
    return max(0, a + t - b)


def merge_notes(base: list[str], ours: list[str], theirs: list[str]) -> list[str]:
    """Ours' notes, then theirs' new ones. A note new on both sides is the same
    rebaseline brought in twice, and is kept once."""
    in_base, ours_new = Counter(base), Counter(ours) - Counter(base)
    merged = list(ours)
    for note in theirs:
        if in_base[note]:
            in_base[note] -= 1
        elif ours_new[note]:
            ours_new[note] -= 1
        else:
            merged.append(note)
    return merged


def merge(base: ledger.Ledger, ours: ledger.Ledger, theirs: ledger.Ledger) -> ledger.Ledger:
    b, a, t = base.entries, ours.entries, theirs.entries
    entries = {e: merge_value(b.get(e, 0), a.get(e, 0), t.get(e, 0)) for e in {*b, *a, *t}}
    return ledger.from_entries(entries, merge_notes(base.rebaselines, ours.rebaselines, theirs.rebaselines))


def rule_names(texts: list[str], path: str | None) -> tuple[str, str]:
    """The rule id and file name for the generated header: from a version's own
    header, else guessed from the ledger's path. The rule itself isn't read; mid
    merge it may be conflicted too."""
    for text in texts:
        if m := _HEADER.search(text):
            return m.group(1), m.group(2)
    stem = Path(path or "ledger.sinbin").name.removesuffix(ledger.SUFFIX)
    return stem, stem + ".toml"


def merge_files(base: Path, ours: Path, theirs: Path, path: str | None = None) -> bool:
    """Merge into `ours`, as git expects of a driver. False when it fell back to a
    text merge that left conflict markers."""
    texts = [p.read_text() for p in (ours, theirs, base)]
    try:
        o, t, b = (ledger.parse(x) for x in texts)
    except ledger.LedgerError as e:
        print(f"sinbin merge: {path or ours}: {e}; falling back to a text merge", file=sys.stderr)
        name = path or "ledger"
        proc = subprocess.run(
            ["git", "merge-file", "-L", f"ours:{name}", "-L", f"base:{name}", "-L", f"theirs:{name}"]
            + [str(ours), str(base), str(theirs)],
            check=False,
        )
        return proc.returncode == 0
    ours.write_text(ledger.render(merge(b, o, t), *rule_names(texts, path)))
    return True


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (3, 4):
        print("usage: sinbin merge-driver BASE OURS THEIRS [PATH]   (git's %O %A %B %P)", file=sys.stderr)
        return 2
    return 0 if merge_files(*map(Path, args[:3]), *args[3:]) else 1


if __name__ == "__main__":
    sys.exit(main())
