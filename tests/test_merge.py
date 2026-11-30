"""The ledger merge driver: entry and note merging, and git driving it for real."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sinbin import ledger, merge
from sinbin.cli import OK, main

NOTE0 = "# rebaseline 2026-11-01 (+10 -0): initial"


def _led(entries: dict[str, int], notes: list[str] = (NOTE0,)) -> ledger.Ledger:
    return ledger.from_entries({ledger.parse_entry(k): n for k, n in entries.items()}, list(notes))


def _text(led: ledger.Ledger) -> str:
    return ledger.render(led, "r", "r.toml")


@pytest.mark.parametrize(
    ("b", "a", "t", "want", "why"),
    [
        (3, 3, 3, 3, "untouched"),
        (3, 2, 3, 2, "ours tightened"),
        (3, 3, 1, 1, "theirs tightened"),
        (3, 2, 2, 2, "the same fix on both sides counts once"),
        (3, 2, 1, 1, "both tightened: the lower, never their sum"),
        (3, 0, 2, 0, "ours fixed it outright"),
        (3, 5, 3, 5, "ours rebaselined"),
        (3, 5, 5, 5, "the same rebaseline on both sides counts once"),
        (3, 5, 4, 6, "two rebaselines add up"),
        (3, 5, 1, 3, "a rebaseline over the other side's fixes"),
        (3, 5, 0, 2, "a rebaseline over the other side fixing them all"),
        (0, 2, 0, 2, "an entry added by a rebaseline"),
        (0, 2, 1, 3, "an entry added on both sides by different rebaselines"),
    ],
)
def test_merge_value(b, a, t, want, why):
    assert merge.merge_value(b, a, t) == want, why


def test_merge_notes_keeps_every_new_note_once_ours_first():
    a, b, c = "# rebaseline 2026-11-02 (+1 -0): a", "# rebaseline 2026-11-03 (+1 -0): b", "# rebaseline x (+1 -0): c"
    assert merge.merge_notes([NOTE0], [NOTE0, a], [NOTE0, b]) == [NOTE0, a, b]
    assert merge.merge_notes([NOTE0], [NOTE0, a, c], [NOTE0, b, c]) == [NOTE0, a, c, b]
    # The same note twice on one side is two rebaselines (audit counts a multiset).
    assert merge.merge_notes([NOTE0], [NOTE0, a], [NOTE0, a, a]) == [NOTE0, a, a]


def test_merge_drops_what_both_sides_fixed():
    base = _led({"a.py": 3, "b.py": 2, "c.py": 4})
    ours = _led({"a.py": 2, "c.py": 4})
    theirs = _led({"a.py": 3, "b.py": 1, "c.py": 1})
    assert merge.merge(base, ours, theirs).entries == {("a.py", ""): 2, ("c.py", ""): 1}


def _files(tmp_path, base, ours, theirs):
    paths = []
    for name, led in (("base", base), ("ours", ours), ("theirs", theirs)):
        p = tmp_path / name
        p.write_text(led if isinstance(led, str) else _text(led))
        paths.append(p)
    return paths


def test_cli_merge_driver_writes_a_canonical_ledger_into_ours(tmp_path):
    a = "# rebaseline 2026-11-02 (+2 -0): ours"
    b, o, t = _files(
        tmp_path,
        _led({"a.py": 3, "b.py": 2}),
        _led({"a.py": 5, "b.py": 2}, [NOTE0, a]),
        _led({"a.py": 3, "b.py": 1}),
    )
    assert main(["merge-driver", str(b), str(o), str(t), "tools/sinbin/r.sinbin"]) == OK
    assert o.read_text() == _text(_led({"a.py": 5, "b.py": 1}, [NOTE0, a]))


def test_header_comes_from_a_version_else_the_path(tmp_path):
    assert merge.rule_names(["1 a.py\n", ledger.render(ledger.Ledger(), "x", "x.json")], "y.sinbin") == ("x", "x.json")
    assert merge.rule_names(["1 a.py\n"], "tools/sinbin/no-init-py.sinbin") == ("no-init-py", "no-init-py.toml")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_an_unparseable_version_falls_back_to_conflict_markers(tmp_path):
    b, o, t = _files(tmp_path, _led({"a.py": 3}), "<<<<<<< debris\n3 a.py\n", _led({"a.py": 2}))
    assert merge.main([str(b), str(o), str(t), "r.sinbin"]) == 1
    assert "<<<<<<< ours:r.sinbin" in o.read_text()


class Repo:
    """A scratch repository with the driver configured, run as git would run it."""

    def __init__(self, root: Path):
        self.root = root
        self.env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        self.git("init", "-q", "-b", "trunk")
        self.git("config", "merge.sinbin.driver", f"'{sys.executable}' -m sinbin.merge %O %A %B %P")
        (root / ".gitattributes").write_text("*.sinbin merge=sinbin\n")

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def commit(self, led: ledger.Ledger, msg: str) -> None:
        (self.root / "r.sinbin").write_text(_text(led))
        self.git("add", "-A")
        assert self.git("commit", "-qm", msg).returncode == 0

    def ledger(self) -> ledger.Ledger:
        return ledger.parse((self.root / "r.sinbin").read_text())


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_rebase_over_concurrent_tightens_and_rebaselines(tmp_path):
    """Each of these conflicts as text: adjacent tightens, and two notes appended
    at the same place."""
    repo = Repo(tmp_path)
    repo.commit(_led({"a.py": 3, "b.py": 2, "c.py": 4, "d.py": 1}), "base")
    mine, trunks = "# rebaseline 2026-11-02 (+2 -0): mine", "# rebaseline 2026-11-03 (+1 -0): trunk's"

    repo.git("checkout", "-qb", "topic")
    repo.commit(_led({"a.py": 2, "b.py": 2, "c.py": 4, "d.py": 1}), "tighten a")
    repo.commit(_led({"a.py": 2, "b.py": 2, "c.py": 6, "d.py": 1}, [NOTE0, mine]), "rebaseline c")

    repo.git("checkout", "-q", "trunk")
    repo.commit(_led({"a.py": 3, "b.py": 1, "c.py": 4}), "tighten b, fix d")
    repo.commit(_led({"a.py": 3, "b.py": 1, "c.py": 5}, [NOTE0, trunks]), "rebaseline c")

    repo.git("checkout", "-q", "topic")
    proc = repo.git("rebase", "trunk")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    led = repo.ledger()
    assert led.entries == {("a.py", ""): 2, ("b.py", ""): 1, ("c.py", ""): 7}
    assert led.rebaselines == [NOTE0, trunks, mine]
    assert (tmp_path / "r.sinbin").read_text() == _text(led)

    # The merged ledger grew past trunk by exactly what the topic's notes declare.
    rule = tmp_path / "r.toml"
    rule.write_text('id = "r"\nsummary = "s"\n[check]\nkind = "path"\n')
    assert main(["audit", str(rule), "--base", "trunk", "--root", str(tmp_path)]) == OK


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_merge_from_a_subdirectory(tmp_path):
    repo = Repo(tmp_path)
    repo.commit(_led({"a.py": 3, "b.py": 2}), "base")
    repo.git("checkout", "-qb", "topic")
    repo.commit(_led({"a.py": 1, "b.py": 2}), "ours")
    repo.git("checkout", "-q", "trunk")
    repo.commit(_led({"a.py": 2, "b.py": 1}), "theirs")
    (tmp_path / "sub").mkdir()
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "topic", "-m", "m"],
        cwd=tmp_path / "sub",
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert repo.ledger().entries == {("a.py", ""): 1, ("b.py", ""): 1}
