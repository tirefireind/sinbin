"""The CLI's exit codes and the fix-it hints agents act on."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from sinbin.cli import BROKEN, FAIL, OK, STALE, main


def _setup(root: Path) -> str:
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x: float\n")
    rule = root / "deny-float.toml"
    rule.write_text(
        'id = "deny-float"\nsummary = "No float."\nhelp = "Use Decimal."\n'
        '[scope]\ninclude = ["src/**"]\n[check]\nkind = "regex"\npattern = "float"\n'
    )
    return str(rule)


def _run(capsys, *argv: str) -> tuple[int, str]:
    rc = main(list(argv))
    out = capsys.readouterr()
    return rc, out.out + out.err


def test_lifecycle(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rule = _setup(tmp_path)
    root = ("--root", str(tmp_path))

    rc, out = _run(capsys, "check", rule, *root)
    assert rc == BROKEN and "rebaseline" in out

    rc, out = _run(capsys, "rebaseline", rule, "--reason", "init", *root)
    assert rc == OK and "(+1 -0)" in out

    rc, out = _run(capsys, "check", rule, *root)
    assert rc == OK and "1 tolerated" in out

    (tmp_path / "src" / "b.py").write_text("y: float\n")
    rc, out = _run(capsys, "check", rule, *root, "--invocation", "bazel run //x --")
    assert rc == FAIL
    assert "src/b.py  (have 1, allowed 0)" in out and "src/b.py:1" in out
    assert "Use Decimal." in out and "Do NOT add or raise" in out

    rc, out = _run(capsys, "show", rule, "--live", *root)
    assert rc == OK and "src/a.py  (have 1, allowed 1)  [tolerated]" in out
    assert "src/b.py  (have 1, allowed 0)  [OVER]" in out

    (tmp_path / "src" / "b.py").unlink()
    (tmp_path / "src" / "a.py").write_text("x: int\n")
    rc, out = _run(capsys, "check", rule, *root, "--invocation", "bazel run //x --")
    # Only stale: a distinct exit status, so CI can run `tighten` itself.
    assert rc == STALE and "STALE" in out and "can come down" in out
    assert "Run: bazel run //x -- tighten deny-float.toml" in out

    rc, out = _run(capsys, "tighten", rule, *root)
    assert rc == OK and "lowered the ledger by 1" in out

    rc, out = _run(capsys, "check", rule, *root)
    assert rc == OK

    rc, out = _run(capsys, "show", rule, *root)
    assert rc == OK and "0 tolerated" in out

    rc, out = _run(capsys, "export", rule, *root)
    assert rc == OK and json.loads(out)[0]["kind"] == "sinbin/ratchet@1"

    # No RULE: every rule with a ledger beside it.
    rc, out = _run(capsys, "check", *root)
    assert rc == OK and "deny-float: ok" in out
    rc, out = _run(capsys, "rebaseline", "--reason", "all", *root)
    assert rc == BROKEN and "by name" in out


def test_rebaseline_only(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rule = _setup(tmp_path)
    root = ("--root", str(tmp_path))
    assert _run(capsys, "rebaseline", rule, "--reason", "init", *root)[0] == OK
    (tmp_path / "src" / "b.py").write_text("y: float\n")
    (tmp_path / "src" / "c.py").write_text("z: float\n")
    rc, out = _run(capsys, "rebaseline", rule, "--reason", "b", "--only", "src/b.py", *root)
    assert rc == OK and "GREW" in out and "src/b.py  (was 0, now 1)" in out and "c.py" not in out
    rc, out = _run(capsys, "check", rule, *root)
    assert rc == FAIL and "src/c.py  (have 1, allowed 0)" in out


def test_broken_rule_exits_2(tmp_path, capsys):
    rule = tmp_path / "bad.json"
    rule.write_text(json.dumps({"id": "Bad Id", "summary": "x", "check": {"kind": "regex", "pattern": "("}}))
    rc, out = _run(capsys, "check", str(rule), "--root", str(tmp_path))
    assert rc == BROKEN and "pattern does not compile" in out


def test_files_from(tmp_path, capsys):
    rule = _setup(tmp_path)
    (tmp_path / "src" / "b.py").write_text("float\n")
    lst = tmp_path / "files.txt"
    lst.write_text("src/a.py\n")
    root = ("--root", str(tmp_path), "--files-from", str(lst))
    assert _run(capsys, "rebaseline", rule, "--reason", "init", *root)[0] == OK
    assert _run(capsys, "check", rule, *root)[0] == OK


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_audit_changed_ledgers(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True)

    git("init", "-q")
    rule = _setup(tmp_path)
    root = ("--root", str(tmp_path))
    assert _run(capsys, "rebaseline", rule, "--reason", "init", *root)[0] == OK
    git("add", "-A")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "topic")

    rc, out = _run(capsys, "audit", "--base", "HEAD", *root)
    assert rc == OK and "no ledger changed" in out

    ledger = tmp_path / "deny-float.sinbin"
    ledger.write_text(ledger.read_text().replace("1 src/a.py", "2 src/a.py"))
    git("commit", "-qam", "sneaky")
    rc, out = _run(capsys, "audit", "--base", "HEAD~1", *root)
    assert rc == FAIL and "grew by 1" in out and "account for 0" in out
