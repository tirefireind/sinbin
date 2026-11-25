"""The ratchet: growth fails, stale entries fail, tighten only lowers, rebaseline is
the only way up and leaves a note. Plus the site-counter mechanisms: site grouping,
limits, measured values, context keys, comment stripping, retirement, export."""

import datetime
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sinbin import engine, ledger
from sinbin.checkers import MAX_KEY, CheckerError, Violation, normalize_key
from sinbin.rule import load_rule

TODAY = datetime.date(2026, 11, 8)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _rule(root: Path, check: dict, include=("src/**",), exclude=(), **extra) -> Path:
    path = root / "rules" / "r.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rule = {"id": "r", "summary": "no", "scope": {"include": list(include), "exclude": list(exclude)}, "check": check}
    path.write_text(json.dumps({**rule, **extra}))
    return path


FLOAT = {"kind": "regex", "pattern": r"\bfloat\b", "key": "line"}


def _baseline(rule_path: Path, root: Path) -> None:
    engine.rebaseline(load_rule(rule_path), root, "initial", today=TODAY)


def _eval(rule_path: Path, root: Path, **kw) -> engine.Result:
    return engine.evaluate(load_rule(rule_path), root, **kw)


def test_clean_after_baseline(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float = 1\ny = 2\n", "src/b.py": "ok\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    res = _eval(rp, tmp_path)
    assert res.ok
    assert res.ledger.entries == {("src/a.py", "x: float = 1"): 1}


def test_new_violation_fails(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float = 1\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/b.py": "def f(y: float): ...\n"})
    res = _eval(rp, tmp_path)
    assert not res.ok
    assert res.over == {("src/b.py", "def f(y: float): ..."): (1, 0)}
    assert [v.where() for v in res.over_violations()] == ["src/b.py:1"]
    assert not res.stale


def test_line_numbers_do_not_matter(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float = 1\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/a.py": "import os\n\n\nx: float = 1\n"})
    assert _eval(rp, tmp_path).ok


def test_duplicate_violations_are_counted(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float\nx: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    assert _eval(rp, tmp_path).ledger.entries == {("src/a.py", "x: float"): 2}
    _write(tmp_path, {"src/a.py": "x: float\nx: float\nx: float\n"})
    res = _eval(rp, tmp_path)
    assert res.over == {("src/a.py", "x: float"): (3, 2)}
    # All occurrences shown: identical violations can't be told apart.
    assert len(res.over_violations()) == 3


def test_fixed_violation_is_stale_and_tighten_lowers_it(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float\nx: float\n", "src/b.py": "y: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/a.py": "x: float\n", "src/b.py": "y: int\n"})
    rf = load_rule(rp)
    res = engine.evaluate(rf, tmp_path)
    assert not res.ok
    assert res.stale == {("src/a.py", "x: float"): (1, 2), ("src/b.py", "y: float"): (0, 1)}

    assert engine.tighten(res) == 2
    res = engine.evaluate(rf, tmp_path)
    assert res.ok
    assert res.ledger.entries == {("src/a.py", "x: float"): 1}
    # The growth history survives a tighten.
    assert res.ledger.rebaselines == ["# rebaseline 2026-11-08 (+3 -0): initial"]


def test_tighten_never_adds_or_raises(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/a.py": "x: float\nx: float\n", "src/b.py": "y: float\n"})
    rf = load_rule(rp)
    engine.tighten(engine.evaluate(rf, tmp_path))
    res = engine.evaluate(rf, tmp_path)
    assert res.ledger.entries == {("src/a.py", "x: float"): 1}
    assert set(res.over) == {("src/a.py", "x: float"), ("src/b.py", "y: float")}


def test_hand_edited_ledger_is_not_canonical(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float\n", "src/b.py": "y: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    rf = load_rule(rp)
    lines = rf.ledger_path.read_text().splitlines()
    rf.ledger_path.write_text("\n".join(lines[:4] + list(reversed(lines[4:]))) + "\n")
    res = engine.evaluate(rf, tmp_path)
    assert not res.over and not res.stale
    assert not res.canonical and not res.ok
    engine.tighten(res)
    assert engine.evaluate(rf, tmp_path).ok


def test_rebaseline_records_growth(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/b.py": "y: float\n"})
    rf = load_rule(rp)
    assert engine.rebaseline(rf, tmp_path, "  vendored  b ", today=TODAY) == {("src/b.py", "y: float"): (0, 1)}
    led, _ = engine.read_ledger(rf)
    assert led.rebaselines[-1] == "# rebaseline 2026-11-08 (+1 -0): vendored b"
    assert engine.evaluate(rf, tmp_path).ok


def test_rebaseline_only_admits_the_named_entries(tmp_path):
    _write(tmp_path, {"src/a.py": "x: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/a.py": "x: float\nx: float\n", "src/b.py": "y: float\n", "src/c.py": "z: float\n"})
    rf = load_rule(rp)
    moved = engine.rebaseline(rf, tmp_path, "vendored b", only=["src/b.py"], today=TODAY)
    assert moved == {("src/b.py", "y: float"): (0, 1)}
    res = engine.evaluate(rf, tmp_path)
    # a.py's growth and c.py were not admitted along with b.py.
    assert set(res.over) == {("src/a.py", "x: float"), ("src/c.py", "z: float")}
    assert res.ledger.rebaselines[-1] == "# rebaseline 2026-11-08 (+1 -0): vendored b"

    # An exact entry, and one that has gone: it is dropped.
    _write(tmp_path, {"src/b.py": "y: int\n"})
    moved = engine.rebaseline(rf, tmp_path, "a grew", only=["src/a.py :: x: float", "src/b.py :: y: float"])
    assert moved == {("src/a.py", "x: float"): (1, 2), ("src/b.py", "y: float"): (1, 0)}

    with pytest.raises(ValueError, match="names nothing"):
        engine.rebaseline(rf, tmp_path, "typo", only=["src/nope.py"])


def test_rebaseline_needs_a_reason(tmp_path):
    rp = _rule(tmp_path, FLOAT)
    with pytest.raises(ValueError):
        engine.rebaseline(load_rule(rp), tmp_path, "   ")


def test_missing_ledger(tmp_path):
    rp = _rule(tmp_path, FLOAT)
    with pytest.raises(engine.LedgerMissing):
        _eval(rp, tmp_path)


def test_scope_include_and_exclude(tmp_path):
    _write(tmp_path, {"src/a.py": "float\n", "src/vendor/b.py": "float\n", "other/c.py": "float\n"})
    rp = _rule(tmp_path, FLOAT, include=["src/**/*.py"], exclude=["src/vendor/"])
    _baseline(rp, tmp_path)
    assert {s for s, _ in _eval(rp, tmp_path).found} == {"src/a.py"}


def test_explicit_file_list_overrides_discovery(tmp_path):
    _write(tmp_path, {"src/a.py": "float\n", "src/b.py": "float\n"})
    rp = _rule(tmp_path, FLOAT)
    rf = load_rule(rp)
    engine.rebaseline(rf, tmp_path, "init", files=["src/a.py"])
    assert engine.evaluate(rf, tmp_path, files=["src/a.py"]).ok
    assert not engine.evaluate(rf, tmp_path).ok


def test_default_key_is_the_file(tmp_path):
    _write(tmp_path, {"src/a.py": "a = float(1)\nb = float(2)\n"})
    rp = _rule(tmp_path, {"kind": "regex", "pattern": r"\bfloat\b"})
    _baseline(rp, tmp_path)
    assert _eval(rp, tmp_path).found == {("src/a.py", ""): 2}
    # Editing a line that carries a tolerated violation doesn't re-key it.
    _write(tmp_path, {"src/a.py": "a = float(10)\nb = float(2)\n"})
    assert _eval(rp, tmp_path).ok


def test_long_keys_stay_distinct():
    a, b = "x" * 300 + "a", "x" * 300 + "b"
    ka, kb = normalize_key(a), normalize_key(b)
    assert ka != kb and len(ka) <= MAX_KEY and ka.startswith("x" * 100)
    assert normalize_key("short  key ") == "short key"


@pytest.mark.parametrize(
    "key,expect",
    [
        ("line", {("src/a.py", "a = float(1) + float(2)"): 2}),
        ("match", {("src/a.py", "float"): 2}),
        ("file", {("src/a.py", ""): 2}),
    ],
)
def test_key_modes(tmp_path, key, expect):
    _write(tmp_path, {"src/a.py": "a = float(1) + float(2)\n"})
    rp = _rule(tmp_path, {**FLOAT, "key": key})
    _baseline(rp, tmp_path)
    assert _eval(rp, tmp_path).found == expect


def test_context_key_names_the_enclosing_function(tmp_path):
    # contact-light's authority-seam ratchet: (path, enclosing function), not lines.
    src = 'fn a() {\n    lookup("s");\n}\n\npub fn b() {\n    let x = 1;\n    lookup("s");\n    lookup("s");\n}\n'
    _write(tmp_path, {"src/a.rs": 'lookup("top");\n' + src})
    check = {"kind": "regex", "pattern": r"\blookup\(", "key": "context", "context": r"^\s*(?:pub\s+)?fn\s+(\w+)"}
    rp = _rule(tmp_path, check)
    _baseline(rp, tmp_path)
    assert _eval(rp, tmp_path).found == {("src/a.rs", "<top>"): 1, ("src/a.rs", "a"): 1, ("src/a.rs", "b"): 2}
    # Moving code around inside a function doesn't churn the ledger.
    _write(tmp_path, {"src/a.rs": 'lookup("top");\n\n\n' + src.replace("let x = 1;", "")})
    assert _eval(rp, tmp_path).ok


def test_context_key_needs_a_context_pattern(tmp_path):
    rp = _rule(tmp_path, {**FLOAT, "key": "context"})
    with pytest.raises(ValueError):
        load_rule(rp)


def test_strip_ignores_comments_and_strings(tmp_path):
    rust = (
        "// as f64 in a comment\n"
        'let s = "as f64 in a string";\n'
        "/* as f64 /* nested */ as f64 */\n"
        'let r = r#"as f64 " raw"#;\n'
        "fn f<'a>(x: &'a i64) -> f64 { *x as f64 }\n"
        "let c = '\"'; let y = 2 as f64;\n"
    )
    _write(tmp_path, {"src/a.rs": rust})
    rp = _rule(tmp_path, {"kind": "regex", "pattern": r"\bas\s+f64\b", "strip": "rust"})
    _baseline(rp, tmp_path)
    assert [v.line for v in _eval(rp, tmp_path).current] == [5, 6]


def test_skip_drops_test_items(tmp_path):
    rust = (
        "fn a(x: i64) -> f64 { x as f64 }\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        '    fn t(x: i64) -> f64 { let s = "}"; x as f64 }\n'
        "}\n"
        "#[cfg(test)]\n"
        "use std::f64 as f64x;\n"
        "fn b(x: i64) -> f64 { x as f64 }\n"
    )
    _write(tmp_path, {"src/a.rs": rust})
    check = {"kind": "regex", "pattern": r"\bas\s+f64\b", "strip": "rust", "skip": [r"#\[cfg\(test\)\]"]}
    rp = _rule(tmp_path, check)
    _baseline(rp, tmp_path)
    assert [v.line for v in _eval(rp, tmp_path).current] == [1, 8]


def test_strip_python(tmp_path):
    py = '"""float in a docstring\nstill float"""\n# float\nx = "float"\ny: float = 1  # float\n'
    _write(tmp_path, {"src/a.py": py})
    rp = _rule(tmp_path, {**FLOAT, "strip": "python"})
    _baseline(rp, tmp_path)
    assert [v.line for v in _eval(rp, tmp_path).current] == [5]


def test_multiline_pattern(tmp_path):
    _write(tmp_path, {"src/a.py": "a\nfoo(\n  bar)\nfoo(baz)\n"})
    rp = _rule(tmp_path, {"kind": "regex", "pattern": r"foo\(\s*bar", "multiline": True, "key": "match"})
    _baseline(rp, tmp_path)
    assert [(v.line, v.key) for v in _eval(rp, tmp_path).current] == [(2, "foo( bar")]


def test_site_groups_per_crate(tmp_path):
    # contact-light's float budgets: counts per (crate, pattern), not per file.
    _write(
        tmp_path,
        {
            "packages/gd/src/a.rs": "x as f64; y as f64;\n",
            "packages/gd/src/b.rs": "z as f64;\n",
            "packages/num/src/c.rs": "w as f64;\n",
            "tools/t.rs": "v as f64;\n",
        },
    )
    check = {"kind": "regex", "pattern": r"\bas\s+f64\b", "key": "match"}
    rp = _rule(tmp_path, check, include=["**/*.rs"], site={"pattern": r"^packages/([^/]+)/"})
    _baseline(rp, tmp_path)
    res = _eval(rp, tmp_path)
    assert res.ledger.entries == {("gd", "as f64"): 3, ("num", "as f64"): 1, ("tools/t.rs", "as f64"): 1}
    # Moving a violation between files of one crate is not a change.
    _write(tmp_path, {"packages/gd/src/a.rs": "x as f64;\n", "packages/gd/src/b.rs": "z as f64; y as f64;\n"})
    assert _eval(rp, tmp_path).ok


def test_limit_makes_a_frozen_ceiling(tmp_path):
    # contact-light's module LOC gate: under the limit is free, over it is frozen.
    _write(tmp_path, {"src/small.py": "1\n" * 3, "src/big.py": "1\n" * 8})
    check = {"kind": "python", "entrypoint": "test_engine:line_count"}
    rp = _rule(tmp_path, check, limit=5)
    _baseline(rp, tmp_path)
    rf = load_rule(rp)
    assert engine.evaluate(rf, tmp_path).ledger.entries == {("src/big.py", "lines"): 8}

    _write(tmp_path, {"src/small.py": "1\n" * 5})  # grows, but within the limit
    assert engine.evaluate(rf, tmp_path).ok
    _write(tmp_path, {"src/small.py": "1\n" * 6})  # crosses the limit
    assert engine.evaluate(rf, tmp_path).over == {("src/small.py", "lines"): (6, 5)}
    _write(tmp_path, {"src/small.py": "1\n", "src/big.py": "1\n" * 9})  # past its frozen size
    assert engine.evaluate(rf, tmp_path).over == {("src/big.py", "lines"): (9, 8)}

    _write(tmp_path, {"src/big.py": "1\n" * 7})  # shrank: the ceiling must follow it down
    res = engine.evaluate(rf, tmp_path)
    assert res.stale == {("src/big.py", "lines"): (7, 8)}
    engine.tighten(res)
    assert engine.evaluate(rf, tmp_path).ledger.entries == {("src/big.py", "lines"): 7}

    _write(tmp_path, {"src/big.py": "1\n" * 4})  # under the limit: the entry goes
    res = engine.evaluate(rf, tmp_path)
    assert res.stale == {("src/big.py", "lines"): (4, 7)}
    engine.tighten(res)
    res = engine.evaluate(rf, tmp_path)
    assert res.ok and not res.ledger.entries


def line_count(files, root, options):
    """A measurement checker for test_limit_makes_a_frozen_ceiling."""
    for f in files:
        yield {"path": f, "key": "lines", "value": len((root / f).read_text().splitlines())}


def test_at_zero_retire(tmp_path):
    _write(tmp_path, {"src/a.py": "float\n"})
    rp = _rule(tmp_path, FLOAT, at_zero="retire")
    _baseline(rp, tmp_path)
    rf = load_rule(rp)
    assert engine.evaluate(rf, tmp_path).ok
    _write(tmp_path, {"src/a.py": "int\n"})
    engine.tighten(engine.evaluate(rf, tmp_path))
    res = engine.evaluate(rf, tmp_path)
    assert res.retire and not res.ok


def test_path_check(tmp_path):
    _write(tmp_path, {"src/pkg/__init__.py": "", "src/pkg/core.py": ""})
    rp = _rule(tmp_path, {"kind": "path"}, include=["**/__init__.py"])
    _baseline(rp, tmp_path)
    led, _ = engine.read_ledger(load_rule(rp))
    assert led.entries == {("src/pkg/__init__.py", ""): 1}


def test_binary_files_are_skipped(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "blob.bin").write_bytes(b"float\0float")
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    assert engine.read_ledger(load_rule(rp))[0].total() == 0


def test_command_check(tmp_path):
    script = tmp_path / "chk.py"
    script.write_text(
        "import json, sys\n"
        "for f in sys.argv[1:]:\n"
        "    print(json.dumps({'path': f, 'key': 'too  long', 'line': 3}))\n"
        "sys.exit(1)\n"
    )
    _write(tmp_path, {"src/a.py": ""})
    check = {"kind": "command", "argv": [sys.executable, str(script)], "ok_exit": [0, 1]}
    rp = _rule(tmp_path, check)
    _baseline(rp, tmp_path)
    res = _eval(rp, tmp_path)
    assert res.ok
    assert res.current == [Violation("src/a.py", "too long", 3, site="src/a.py")]


def test_command_measurement_with_explicit_sites(tmp_path):
    # contact-light's retired-instruction pins: a benchmark reports a number per
    # target; the ledger pins it exactly, so any move fails until it is re-pinned.
    script = tmp_path / "bench.py"
    script.write_text(
        "import json, os\n"
        "n = int(open(os.path.join(os.getcwd(), 'n')).read())\n"
        "print(json.dumps({'site': '//pkg:habitat', 'key': 'instructions', 'value': n}))\n"
    )
    (tmp_path / "n").write_text("138")
    check = {"kind": "command", "argv": [sys.executable, str(script)], "pass_files": False}
    rp = _rule(tmp_path, check)
    _baseline(rp, tmp_path)
    rf = load_rule(rp)
    assert engine.evaluate(rf, tmp_path).ledger.entries == {("//pkg:habitat", "instructions"): 138}
    (tmp_path / "n").write_text("140")
    assert engine.evaluate(rf, tmp_path).over == {("//pkg:habitat", "instructions"): (140, 138)}
    (tmp_path / "n").write_text("122")
    assert engine.evaluate(rf, tmp_path).stale == {("//pkg:habitat", "instructions"): (122, 138)}


def test_command_check_failure_is_not_a_violation(tmp_path):
    _write(tmp_path, {"src/a.py": ""})
    rp = _rule(tmp_path, {"kind": "command", "argv": [sys.executable, "-c", "import sys; sys.exit(3)"]})
    with pytest.raises(CheckerError):
        engine.rebaseline(load_rule(rp), tmp_path, "init")


def test_command_bad_value(tmp_path):
    _write(tmp_path, {"src/a.py": ""})
    code = "import json; print(json.dumps({'path': 'x', 'value': -1}))"
    rp = _rule(tmp_path, {"kind": "command", "argv": [sys.executable, "-c", code], "pass_files": False})
    with pytest.raises(CheckerError):
        engine.rebaseline(load_rule(rp), tmp_path, "init")


def big_files(files, root, options):
    """A python-kind checker for test_python_check."""
    for f in files:
        n = len((root / f).read_text().splitlines())
        if n > options["max_lines"]:
            yield {"path": f, "key": f"{n} lines"}


def test_python_check(tmp_path):
    _write(tmp_path, {"src/a.py": "1\n2\n3\n", "src/b.py": "1\n"})
    check = {"kind": "python", "entrypoint": "test_engine:big_files", "options": {"max_lines": 2}}
    rp = _rule(tmp_path, check)
    _baseline(rp, tmp_path)
    assert engine.read_ledger(load_rule(rp))[0].entries == {("src/a.py", "3 lines"): 1}


def test_annotation(tmp_path, monkeypatch):
    _write(tmp_path, {"src/a.py": "x: float\nx: float\n", "src/b.py": "y: float\n"})
    rp = _rule(tmp_path, FLOAT)
    _baseline(rp, tmp_path)
    _write(tmp_path, {"src/c.py": "z: float\n"})
    a = engine.annotation(_eval(rp, tmp_path))
    assert a["kind"] == "sinbin/ratchet@1" and a["key"] == "r" and a["num"] == 4
    v = a["value"]
    assert (v["total"], v["allowed"], v["over"], v["stale"], v["ok"]) == (4, 3, 1, 0, False)
    assert v["detail"] == "entry" and v["counts"]["src/a.py :: x: float"] == 2

    # Too big for midden's value cap: fall back to per-site totals, then to none.
    by_site = {"src/a.py": 2, "src/b.py": 1, "src/c.py": 1}
    site_size = len(engine.json_bytes({**v, "detail": "site", "counts": by_site}))
    assert site_size < len(engine.json_bytes(v))
    monkeypatch.setattr(engine, "MIDDEN_VALUE_BUDGET", site_size)
    v = engine.annotation(_eval(rp, tmp_path))["value"]
    assert v["detail"] == "site" and v["counts"] == by_site
    monkeypatch.setattr(engine, "MIDDEN_VALUE_BUDGET", 10)
    v = engine.annotation(_eval(rp, tmp_path))["value"]
    assert v["detail"] == "none" and "counts" not in v


def test_annotation_num_is_the_excess_over_the_limit(tmp_path):
    # Two modules over a 5-line ceiling, by 3 and 1: the burn-down is 4, not 15.
    _write(tmp_path, {"src/a.py": "1\n" * 8, "src/b.py": "1\n" * 6, "src/c.py": "1\n"})
    rp = _rule(tmp_path, {"kind": "python", "entrypoint": "test_engine:line_count"}, limit=5)
    _baseline(rp, tmp_path)
    a = engine.annotation(_eval(rp, tmp_path))
    assert a["num"] == 4 and a["value"]["excess"] == 4 and a["value"]["total"] == 14


def test_all_rules_pairs_ledgers_with_rules(tmp_path):
    rp = _rule(tmp_path, FLOAT)
    _write(tmp_path, {"src/a.py": "x: float\n"})
    _baseline(rp, tmp_path)
    assert engine.all_rules(tmp_path) == [rp]
    (tmp_path / "rules" / "orphan.sinbin").write_text("")
    with pytest.raises(ValueError, match="no rule beside it"):
        engine.all_rules(tmp_path)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_audit_and_git_discovery(tmp_path):
    _git(tmp_path, "init", "-q")
    _write(tmp_path, {"src/a.py": "float\n", ".gitignore": "src/ignored.py\n", "src/ignored.py": "float\n"})
    rp = _rule(tmp_path, FLOAT)
    rf = load_rule(rp)
    _baseline(rp, tmp_path)
    # .gitignore'd files are not scanned in a checkout.
    assert engine.read_ledger(rf)[0].entries == {("src/a.py", "float"): 1}
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")

    base = engine.merge_base(tmp_path, "HEAD")
    assert engine.changed_ledgers(tmp_path, base) == []

    def hand_raise(entry, n):
        led, _ = engine.read_ledger(rf)
        led.entries[entry] = n
        rf.ledger_path.write_text(ledger.render(led, "r", rf.path.name))

    # Hand-raised ledger: a bigger number with no rebaseline note.
    _write(tmp_path, {"src/a.py": "float\nfloat\n"})
    hand_raise(("src/a.py", "float"), 2)
    assert engine.changed_ledgers(tmp_path, base) == [rf.ledger_path]
    a = engine.audit(rf.ledger_path, tmp_path, base)
    assert a.raised == {("src/a.py", "float"): (1, 2)}
    assert not a.ok

    # Papering over a hand edit with a rebaseline doesn't help: the note is
    # measured from the edited ledger, so it declares +0.
    engine.rebaseline(rf, tmp_path, "cover", today=TODAY)
    a = engine.audit(rf.ledger_path, tmp_path, base)
    assert (a.grown, a.declared) == (1, 0) and not a.ok

    # The same growth through rebaseline alone passes the audit.
    _git(tmp_path, "checkout", "--", str(rf.ledger_path))
    engine.rebaseline(rf, tmp_path, "vendored b", today=TODAY)
    a = engine.audit(rf.ledger_path, tmp_path, base)
    assert a.ok and a.new_rebaselines and (a.grown, a.declared) == (1, 1)

    # A note doesn't license growth beyond what it declared.
    _write(tmp_path, {"src/b.py": "float\n"})
    hand_raise(("src/b.py", "float"), 1)
    a = engine.audit(rf.ledger_path, tmp_path, base)
    assert (a.grown, a.declared) == (2, 1) and not a.ok

    # An identical note (same day, same reason) as one already at base is still new.
    engine.rebaseline(rf, tmp_path, "vendored b", today=TODAY)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "rebaselined")
    base = engine.merge_base(tmp_path, "HEAD")
    _write(tmp_path, {"src/c.py": "float\n"})
    engine.rebaseline(rf, tmp_path, "vendored b", today=TODAY)
    a = engine.audit(rf.ledger_path, tmp_path, base)
    assert a.new_rebaselines == ["# rebaseline 2026-11-08 (+1 -0): vendored b"] and a.ok

    with pytest.raises(ValueError):
        engine.merge_base(tmp_path, "no-such-ref")
    with pytest.raises(ValueError, match="outside"):
        engine.audit(tmp_path.parent / "elsewhere.sinbin", tmp_path, base)


@pytest.mark.parametrize("rule,complaint", [
    ({"id": "x", "summary": "s", "check": {"kind": "regex", "pattern": "a"}, "limt": 1}, "unknown field(s) limt"),
    ({"id": "x", "summary": "s", "check": {"kind": "regex", "pattern": "a", "keys": "line"}}, "check: unknown field(s) keys"),
    ({"id": "x", "summary": "s", "check": {"kind": "glob"}}, "check.kind: expected one of path, regex, command, python"),
    ({"id": "x", "summary": "s", "check": {"kind": "regex"}}, "check.pattern: required"),
    ({"id": "x", "summary": "s", "check": {"kind": "regex", "pattern": ""}}, "check.pattern: expected a non-empty string"),
    ({"id": "x", "summary": "s", "check": {"kind": "regex", "pattern": "a", "key": "lines"}}, "check.key: expected one of"),
    ({"id": "x", "summary": "s", "check": {"kind": "regex", "pattern": "a", "skip": ["("]}}, "check.skip: pattern does not compile"),
    ({"id": "x", "summary": "s", "check": {"kind": "regex", "pattern": "a", "multiline": "yes"}}, "check.multiline: expected true or false"),
    ({"id": "x", "summary": "s", "check": {"kind": "command", "argv": []}}, "check.argv: required"),
    ({"id": "x", "summary": "s", "check": {"kind": "command", "argv": ["x"], "ok_exit": ["0"]}}, "check.ok_exit: expected a list of exit codes"),
    ({"id": "x", "summary": "s", "check": {"kind": "python", "entrypoint": "nocolon"}}, "check.entrypoint: expected module:function"),
    ({"id": "x", "summary": "s", "check": {"kind": "path"}, "limit": -1}, "limit: expected an integer of at least 0"),
    ({"id": "x", "summary": "s", "check": {"kind": "path"}, "at_zero": "never"}, "at_zero: expected one of keep, retire"),
    ({"id": "x", "summary": "s", "check": {"kind": "path"}, "scope": {"include": "src/**"}}, "scope.include: expected a list of strings"),
    ({"id": "x", "summary": "s", "check": {"kind": "path"}, "site": {"pattern": "("}}, "site.pattern: pattern does not compile"),
    ({"summary": "s", "check": {"kind": "path"}}, "id: required"),
    ({"id": "Bad", "summary": 3, "check": {"kind": "path"}}, "id: expected lowercase letters, digits and dashes; got 'Bad'; summary: expected a string"),
])
def test_a_malformed_rule_is_refused_naming_every_bad_field(tmp_path, rule, complaint):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(rule))
    with pytest.raises(ValueError) as refused:
        load_rule(path)
    assert complaint in str(refused.value) and str(path) in str(refused.value)


def test_a_rule_loads_with_its_defaults(tmp_path):
    path = tmp_path / "ok.json"
    path.write_text(json.dumps({"id": "deny-x", "summary": "s",
                                "check": {"kind": "python", "entrypoint": "m:f", "options": {"n": 1}}}))
    rf = load_rule(path)
    assert (rf.rule.scope.include, rf.rule.scope.exclude, rf.rule.site.pattern, rf.rule.limit, rf.rule.at_zero) == (
        ("**",), (), None, 0, "keep")
    assert (rf.rule.check.kind, rf.rule.check.entrypoint, dict(rf.rule.check.options)) == ("python", "m:f", {"n": 1})
    assert rf.ledger_path == tmp_path / "ok.sinbin"
