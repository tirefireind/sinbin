"""sinbin: deny rules and site counters, ratcheted down by remove-only ledgers.

    sinbin check [RULE...]                 fail on growth, stale ledger entries or a hand-edited ledger
    sinbin show [RULE...] [--live]         list what's tolerated (and, live, where it is now)
    sinbin tighten [RULE...]               lower the ledger to what still violates
    sinbin rebaseline RULE... --reason R   reset the ledger to what violates now (grows it)
               [--only SITE[ :: KEY]]...   ... or just these entries
    sinbin audit [RULE...] --base REF      fail if a ledger grew since REF by more than its rebaselines say
    sinbin export [RULE...]                print each rule's state as a midden annotation (JSON)
    sinbin merge-driver BASE OURS THEIRS [PATH]   git's merge driver for ledgers (%O %A %B %P)

With no RULE, every rule in the checkout with a ledger beside it (audit: every
ledger changed since REF).

Exit status: 0 clean; 1 something a person must fix (a violation, a retired rule,
a hand-grown ledger); 2 a broken rule or usage; 3 only stale or non-canonical
ledgers, which `tighten` repairs.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import subprocess
import sys
from pathlib import Path


from sinbin import engine, ledger, merge
from sinbin.checkers import CheckerError
from sinbin.rule import RuleFile, load_rule

OK, FAIL, BROKEN, STALE = 0, 1, 2, 3


def _workdir() -> Path:
    return Path(os.environ.get("BUILD_WORKING_DIRECTORY") or os.getcwd())


def _default_root() -> Path:
    if ws := os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        return Path(ws)
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=_workdir(), capture_output=True, text=True, check=False
    )
    return Path(proc.stdout.strip()) if proc.returncode == 0 else _workdir()


class Ctx:
    def __init__(self, args: argparse.Namespace):
        self.wd = wd = _workdir()
        self.root = (wd / args.root).resolve() if args.root else _default_root().resolve()
        self.invocation = args.invocation
        files = list(args.file or [])
        if args.files_from:
            files += [ln for ln in (wd / args.files_from).read_text().splitlines() if ln.strip()]
        self.files = files if (args.file is not None or args.files_from) else None
        if args.ledger and len(args.rules) != 1:
            raise SystemExit("sinbin: --ledger takes exactly one RULE")
        self.named = bool(args.rules)
        self._args = args

    @functools.cached_property
    def rules(self) -> list[RuleFile]:
        args = self._args
        if not args.rules:
            found = engine.all_rules(self.root)
            if not found:
                raise ValueError(f"no rules with a ledger under {self.root}")
            return [load_rule(r) for r in found]
        ledger_path = (self.wd / args.ledger) if args.ledger else None
        return [load_rule(self._find(r), ledger_path) for r in args.rules]

    def _find(self, rule: str) -> Path:
        """A rule path as given, from the working directory; failing that, from the
        root, so the root-relative paths in fix-it hints work from anywhere."""
        here = self.wd / rule
        return here if here.exists() or not (self.root / rule).exists() else self.root / rule

    def rel(self, path: Path) -> str:
        # Unresolved first: under Bazel the rule is a runfiles symlink whose target
        # lives elsewhere, and the hint should name the repo path. The working
        # directory second: a sinbin_test scanning a mirrored tree runs from the main
        # repository, where the rule and ledger are.
        here = [Path(os.path.abspath(self.root)), Path(os.path.abspath(self.wd))]
        for p, r in [(Path(os.path.abspath(path)), r) for r in here] + [(path.resolve(), self.root)]:
            if p.is_relative_to(r):
                return p.relative_to(r).as_posix()
        return str(path)

    def hint(self, verb: str, rf: RuleFile, extra: str = "") -> str:
        return f"{self.invocation} {verb} {self.rel(rf.path)}{extra}"


# Violation sites listed under one over-the-limit entry before eliding the rest.
SHOWN = 20


def _p(*lines: str) -> None:
    for line in lines:
        print(line)


def _indent(text: str, by: str = "    ") -> list[str]:
    return [by + ln if ln else "" for ln in text.strip().splitlines()]


def _pairs(rows: dict, label: str, by: str = "    ") -> list[str]:
    a, b = label.split("/")
    return [f"{by}{ledger.format_entry(e)}  ({a} {x}, {b} {y})" for e, (x, y) in rows.items()]


def cmd_check(ctx: Ctx) -> int:
    status = OK
    for rf in ctx.rules:
        res = engine.evaluate(rf, ctx.root, ctx.files)
        rule, led_name = rf.rule, ctx.rel(rf.ledger_path)
        if res.ok:
            _p(
                f"sinbin: {rule.id}: ok ({res.ledger.total()} tolerated across {len(res.ledger.entries)} entries in {led_name})"
            )
            continue
        if res.needs_person:
            status = FAIL
            _p(f"sinbin: {rule.id}: FAIL ({rule.summary})")
        else:
            status = status if status == FAIL else STALE
            _p(f"sinbin: {rule.id}: STALE (nothing new; the ledger has to come down)")
        over = res.over
        if over:
            _p("", f"  {len(over)} entr(y/ies) over what {led_name} tolerates (limit without an entry: {rule.limit}):")
            by_entry: dict = {}
            for v in res.over_violations():
                by_entry.setdefault(v.entry, []).append(v)
            for e, (have, allowed) in over.items():
                _p(f"    {ledger.format_entry(e)}  (have {have}, allowed {allowed})")
                vs = by_entry.get(e, [])
                for v in vs[:SHOWN]:
                    detail = f"  {v.key}" if v.key and v.key != e[1] else ""
                    weight = f"  [{v.value}]" if v.value != 1 else ""
                    _p(f"      {v.where()}{detail}{weight}")
                if len(vs) > SHOWN:
                    _p(f"      ... and {len(vs) - SHOWN} more (`{ctx.hint('show', rf, ' --live')}`)")
            if rule.help:
                _p("", *_indent(rule.help, "  "))
            _p(
                "",
                "  Fix them. Do NOT add or raise ledger lines: the ledger is remove-only, and it",
                "  grows only through a deliberate, reviewed `rebaseline` the repo owner signs off on.",
            )
        stale = res.stale
        if stale:
            _p("", "  Ledger entries that can come down (the ledger only shrinks):", *_pairs(stale, "have/listed"))
        if not res.canonical and not stale:
            _p("", f"  {led_name} is not in canonical form (generated header, sorted, no blank lines).")
        if stale or not res.canonical:
            _p(f"  Run: {ctx.hint('tighten', rf)}")
        if res.retire:
            _p(
                "",
                f"  Nothing is left over the limit: this count-down ratchet is done. Delete {ctx.rel(rf.path)},",
                f"  {led_name} and the test target that runs them.",
            )
        _p("")
    return status


def cmd_show(ctx: Ctx, live: bool) -> int:
    for rf in ctx.rules:
        led, _ = engine.read_ledger(rf)
        rule = rf.rule
        _p(
            f"{rule.id}: {led.total()} tolerated across {len(led.entries)} entries in {ctx.rel(rf.ledger_path)} -- {rule.summary}"
        )
        if not live:
            _p(*[f"  {n} {ledger.format_entry(e)}" for e, n in sorted(led.entries.items())])
            continue
        res = engine.evaluate(rf, ctx.root, ctx.files)
        found, over = res.found, res.over
        by_entry: dict = {}
        for v in res.current:
            by_entry.setdefault(v.entry, []).append(v)
        for e in sorted(set(found) | set(led.entries)):
            have, allowed = found.get(e, 0), res.allowed(e)
            if have <= rule.limit and e not in led.entries:
                continue
            mark = "OVER" if e in over else ("can tighten" if have < allowed else "tolerated")
            _p(f"  {ledger.format_entry(e)}  (have {have}, allowed {allowed})  [{mark}]")
            for v in by_entry.get(e, []):
                detail = f"  {v.key}" if v.key and v.key != e[1] else ""
                _p(f"      {v.where()}{detail}" + (f"  [{v.value}]" if v.value != 1 else ""))
    return OK


def cmd_tighten(ctx: Ctx) -> int:
    status = OK
    for rf in ctx.rules:
        res = engine.evaluate(rf, ctx.root, ctx.files)
        dropped = engine.tighten(res)
        left = sum(engine.tightened(res).values())
        _p(f"sinbin: {rf.rule.id}: lowered the ledger by {dropped}; {left} still tolerated.")
        if res.over:
            status = FAIL
            _p(f"  {len(res.over)} entr(y/ies) still over; tighten never raises them. See `{ctx.hint('check', rf)}`.")
    return status


def cmd_rebaseline(ctx: Ctx, reason: str, only: list[str]) -> int:
    if not ctx.named:
        raise ValueError("rebaseline needs the RULE(s) to rebaseline, by name")
    for rf in ctx.rules:
        moved = engine.rebaseline(rf, ctx.root, reason, ctx.files, only=only)
        raised = {e: ab for e, ab in moved.items() if ab[1] > ab[0]}
        up = sum(b - a for a, b in raised.values())
        down = sum(a - b for a, b in moved.values() if b < a)
        _p(f"sinbin: {rf.rule.id}: rebaselined {ctx.rel(rf.ledger_path)} (+{up} -{down}).")
        if raised:
            _p("  The ledger GREW. Say why in the PR; reviewers see these lines and the `# rebaseline` note:")
            _p(*_pairs(raised, "was/now"))
    return OK


def cmd_audit(ctx: Ctx, base: str) -> int:
    status = OK
    mb = engine.merge_base(ctx.root, base)
    if ctx.named:
        targets = [(rf.rule.id, rf.ledger_path) for rf in ctx.rules]
    else:
        targets = [(p.name[: -len(ledger.SUFFIX)], p) for p in engine.changed_ledgers(ctx.root, mb)]
        if not targets:
            _p(f"sinbin: no ledger changed since {base} ({mb[:12]}).")
    for rule_id, path in targets:
        a = engine.audit(path, ctx.root, mb)
        down = sum(x - y for x, y in a.lowered.values())
        _p(f"sinbin: {rule_id}: {ctx.rel(path)} vs {base} ({mb[:12]}): +{a.grown} -{down}")
        for note in a.new_rebaselines:
            _p(f"  {note}")
        if a.raised:
            rows = _pairs(a.raised, "was/now")
            more = [f"    ... and {len(rows) - SHOWN} more"] if len(rows) > SHOWN else []
            _p("  raised or added:", *rows[:SHOWN], *more)
        if not a.ok:
            status = FAIL
            _p(
                f"  FAIL: grew by {a.grown}, but its new `# rebaseline` notes account for {a.declared};",
                "  the rest was hand-edited. Undo it, or rebaseline with a reason the repo owner signs off on.",
            )
    return status


def cmd_export(ctx: Ctx) -> int:
    """One midden annotation per rule, as a JSON list on stdout."""
    annotations = [engine.annotation(engine.evaluate(rf, ctx.root, ctx.files)) for rf in ctx.rules]
    print(json.dumps(annotations, indent=1, sort_keys=True))
    return OK


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "rules", nargs="*", metavar="RULE", help="rule file(s) (.toml or .json); default: every rule with a ledger"
    )
    common.add_argument("--root", help="tree the scope globs are relative to (default: the git checkout)")
    common.add_argument("--ledger", help="ledger file (default: the rule's name with .sinbin; one RULE only)")
    common.add_argument("--file", action="append", help="check exactly these files (relative to root), not a scan")
    common.add_argument(
        "--files-from", help="a file (path from the working directory) listing --file paths, one per line"
    )
    common.add_argument(
        "--invocation", default="sinbin", help="how to spell this tool in fix-it hints (e.g. `bazel run //x --`)"
    )

    p = argparse.ArgumentParser(prog="sinbin", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", parents=[common], help="fail on growth, stale ledger entries or a hand-edited ledger")
    show = sub.add_parser("show", parents=[common], help="list what the ledger tolerates")
    show.add_argument("--live", action="store_true", help="also scan and show where each violation is now")
    sub.add_parser("tighten", parents=[common], help="lower the ledger to what still violates")
    rb = sub.add_parser("rebaseline", parents=[common], help="reset the ledger to what violates now")
    rb.add_argument("--reason", required=True, help="why; recorded in the ledger and shown in review")
    rb.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="ENTRY",
        help="reset just this entry (`SITE :: KEY`) or site (`SITE`); repeatable. Default: the whole ledger",
    )
    au = sub.add_parser("audit", parents=[common], help="fail if a ledger grew since --base without a rebaseline")
    au.add_argument(
        "--base", required=True, help="git revision; ledgers are compared at its merge-base with HEAD (origin/trunk)"
    )
    sub.add_parser("export", parents=[common], help="print each rule's state as a midden annotation (JSON)")
    md = sub.add_parser("merge-driver", help="merge a ledger's three versions into OURS, as a git merge driver")
    md.add_argument("base", help="the common ancestor (git's %%O)")
    md.add_argument("ours", help="our version, overwritten with the merge (git's %%A)")
    md.add_argument("theirs", help="their version (git's %%B)")
    md.add_argument("path", nargs="?", help="the ledger's path in the tree (git's %%P)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.cmd == "merge-driver":
        return merge.main([args.base, args.ours, args.theirs, *([args.path] if args.path else [])])
    try:
        ctx = Ctx(args)
        if args.cmd == "check":
            return cmd_check(ctx)
        if args.cmd == "show":
            return cmd_show(ctx, args.live)
        if args.cmd == "tighten":
            return cmd_tighten(ctx)
        if args.cmd == "rebaseline":
            return cmd_rebaseline(ctx, args.reason, args.only)
        if args.cmd == "export":
            return cmd_export(ctx)
        return cmd_audit(ctx, args.base)
    except engine.LedgerMissing as e:
        print(
            f"sinbin: no ledger at {e}. Create it with `sinbin rebaseline RULE --reason 'initial baseline'`.",
            file=sys.stderr,
        )
        return BROKEN
    except (ValueError, OSError, CheckerError) as e:
        print(f"sinbin: {e}", file=sys.stderr)
        return BROKEN
