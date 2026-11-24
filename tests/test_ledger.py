"""Ledger format: parse/render round trip, canonical form, counted entries."""

import pytest

from sinbin import ledger


def test_render_is_sorted_and_counted():
    led = ledger.from_entries(
        {("b.py", "x"): 2, ("a.py", ""): 1, ("c.py", ""): 0}, ["# rebaseline 2026-01-01 (+3 -0): i"]
    )
    text = ledger.render(led, "r", "r.toml")
    body = [ln for ln in text.splitlines() if not ln.startswith("#")]
    assert body == ["1 a.py", "2 b.py :: x"]
    assert "# rebaseline 2026-01-01 (+3 -0): i" in text


def test_round_trip():
    led = ledger.from_entries(
        {("a.py", "k :: with sep = 5"): 3, ("crate-x", ""): 1042}, ["# rebaseline 2026 (+2 -0): x"]
    )
    text = ledger.render(led, "r", "r.toml")
    back = ledger.parse(text)
    assert back.entries == {("a.py", "k :: with sep = 5"): 3, ("crate-x", ""): 1042}
    assert back.rebaselines == led.rebaselines
    assert ledger.render(back, "r", "r.toml") == text


def test_parse_ignores_blank_and_comment_lines_but_keeps_rebaselines():
    led = ledger.parse("# hi\n\n1 a.py\n# rebaseline 2026 (+1 -0): why\n")
    assert led.total() == 1
    assert led.rebaselines == ["# rebaseline 2026 (+1 -0): why"]


@pytest.mark.parametrize("bad", [" 1 a.py", "a.py", "1 a.py ", "x a.py", "1 a.py\n1 a.py"])
def test_malformed_lines_are_errors(bad):
    with pytest.raises(ledger.LedgerError):
        ledger.parse(bad + "\n")


def test_site_with_separator_is_refused():
    with pytest.raises(ledger.LedgerError):
        ledger.format_entry(("a :: b.py", ""))
