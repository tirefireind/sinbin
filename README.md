# sinbin

> Where offenders sit until they've served their time, and from which nobody new is admitted.

sinbin ratchets a codebase's violations of a rule down to zero. It pairs a **deny
rule** (something that must not appear: `float` in money code, an `__init__.py`, an
import across a layer boundary) or a **site counter** (how many float crossings per
crate, how many lines per module, how many instructions per derivation) with a
**ledger**: a point-in-time, remove-only record of what already exists. Then:

- anything over what the ledger tolerates fails `bazel test` (fix it);
- a ledger entry above what is actually there also fails (lower it, so the ledger only
  ever shrinks);
- the ledger grows only through an explicit `rebaseline` that records why, in the
  file, where review sees it.

Whoever introduces a violation, agent or human, has to clean it up, and whoever fixes
one has to cross it off. The ledger is also the answer to "what is still allowed to
violate, and where?": it is a sorted text file next to the rule.

## The model

A checker reports **violations**. Each has a **site** (where it is counted: a file by
default, or a crate, a Bazel target, anything the rule groups by), a **key** (a
location-stable identity inside the site: never a line number) and a **value** (1 for
an occurrence; a size for a measurement). Values at one `(site, key)` add up to what it
**has**.

Every `(site, key)` is **allowed** its ledger value if the ledger lists it, else the
rule's `limit` (default 0). Then `have > allowed` fails, and a listed entry with
`have < allowed` (or one the limit alone now covers) fails as stale.

That one comparison covers the shapes below:

| shape | rule |
|---|---|
| deny rule, zero tolerated | `limit = 0`, one entry per offending site |
| count ceiling per group (per crate, per directory) | `[site] pattern`, `key = "match"` or `"file"` |
| size ceiling, frozen where already exceeded (module LOC ≤ 1200) | `limit = 1200`, a measuring checker; only oversize sites get entries |
| pinned exact measurement (instructions per run) | a measuring checker, `limit = 0`; any move fails until tightened or rebaselined |
| count-down inventory that should disappear | `at_zero = "retire"`: at zero the check fails and says to delete the rule |

## Rules

One rule per TOML (or JSON) file, validated by the standard library
([`rule.py`](src/sinbin/rule.py)):

```toml
id = "deny-float"                   # [a-z0-9-]+, names the rule in output
summary = "No float in money code: use decimal.Decimal."
help = "Replace the float with decimal.Decimal."   # printed under failures
limit = 0                           # what a (site, key) may weigh without an entry
at_zero = "keep"                    # or "retire"

[scope]                             # gitignore-style, relative to the root
include = ["src/shop/**/*.py"]      # default ["**"]
exclude = ["src/shop/vendor/"]

[site]                              # optional; default: the file's path
pattern = '^src/([^/]+)/'           # first capture group (or the match) names the site

[check]
kind = "regex"
pattern = '\bfloat\b'
key = "file"                        # file (default) | line | match | context
strip = "python"                    # none | c | rust | python | gdscript
```

Check kinds:

| kind | reports | key |
|---|---|---|
| `path` | every in-scope file | none |
| `regex` | every match of `pattern`, value 1 | `file` (default): none, one count per site; `line`: the matched line, whitespace-collapsed; `match`: the matched text; `context`: the nearest line at or above matching `context` (e.g. the enclosing `fn`'s name), or `<top>` |
| `command` | each JSON line `{"path"\|"site", "key"?, "value"?, "line"?}` printed by `argv` (plus the in-scope files unless `pass_files = false`), run from the root; exit codes outside `ok_exit` are checker failures | the checker's |
| `python` | each item yielded by `module:function(files=, root=, options=)` (a `Violation` or the same mapping) | the checker's |

The `regex` checker's lexing options are language-aware without being a parser:

- `strip` blanks comments and string literals, keeping line and column numbers. It
  handles nested Rust block comments, raw strings and lifetimes, and Python triple
  quotes.
- `skip` lists markers whose item is dropped: from the marker to the end of the next
  balanced `{...}`, or to a `;` met first. `skip = ['#\[cfg\(test\)\]']` drops Rust
  test modules and items.
- `multiline` matches over the whole file rather than line by line.

`command` and `python` are the extension points for anything a regex can't express:
AST walks, import graphs, logical LOC, benchmarks. They also wrap an existing linter
or scanner, so its findings are ratcheted rather than waived. A checker that emits
`site` itself (a Bazel label, `table/crate`) isn't tied to files at all.

Prefer the coarsest key that still says where to look. With `key = "line"`, editing
a line that carries a tolerated violation re-keys it: the old entry goes stale, the
new one is over, and the edit has to fix the violation (or rebaseline). Sometimes
that is the point; usually a per-file count (`file`) or per-variant count
(`match`) is what a ratchet wants. Keys over 200 characters are cut and end in a
digest of the whole key, so they stay distinct.

## Ledgers

`<rule>.sinbin` beside `<rule>.toml`:

```
# sinbin ledger: survivors of rule `deny-float` (deny-float.toml).
# REMOVE-ONLY. Fix a violation, then lower its line with `sinbin tighten`.
# Never raise or add lines by hand: that needs `sinbin rebaseline --reason`.
# rebaseline 2026-11-08 (+3 -0): example fixture: the floats the fixture is built around
2 src/shop/cart.py :: def legacy_discount(price: float) -> float:
1 src/shop/tax.py :: RATE: float = 0.0825
```

- One line per `(site, key)` over the limit: `<value> <site>[ :: <key>]`. A diff shows
  exactly which sites moved and by how much.
- No line numbers. The site and key are chosen to survive edits elsewhere, so a ledger
  diff only moves when a violation itself appears, changes or goes away.
- Sorted, with a generated header. A ledger out of canonical form fails `check` too, so
  hand edits and merge-conflict debris don't creep in; `tighten` re-canonicalises.
- The `# rebaseline` lines are the ledger's growth history. They are kept for good.

## Commands

```
sinbin check [RULE...]                 fail on growth, stale entries, a non-canonical ledger, or a retired rule
sinbin show [RULE...] [--live]         what is tolerated; --live scans and marks each [tolerated], [OVER] or [can tighten]
sinbin tighten [RULE...]               lower the ledger to what still violates (never raises or adds)
sinbin rebaseline RULE... --reason R   rewrite the ledger to what is over the limit now, and record R
                  [--only ENTRY]...    ... or only these entries (`SITE :: KEY`) or sites (`SITE`)
sinbin audit [RULE...] --base REF      fail if a ledger grew since its merge-base with REF by more than its new rebaselines declare
sinbin export [RULE...]                each rule's state as a midden annotation (JSON, stdout)
sinbin merge-driver BASE OURS THEIRS [PATH]   git's merge driver for ledgers (see Merging)
```

With no RULE, a command takes every rule in the checkout with a ledger beside it;
`audit` takes every ledger changed since the merge-base. A rule whose `python`
checker needs a module only runs in a sinbin that can import it (see Bazel).

Exit status:

| | |
|---|---|
| 0 | clean |
| 1 | a person has to act: a violation over the ledger, a retired rule, a hand-grown ledger |
| 2 | a broken rule, a missing ledger, a usage error |
| 3 | only stale entries or a non-canonical ledger: `tighten` repairs it, so CI can |

Common flags: `--root` (default: the git checkout, or the Bazel workspace under
`bazel run`), `--ledger`, `--file`/`--files-from` (check exactly these files instead
of scanning; `--files-from` names a file from the working directory, listing paths
from the root). Rule paths resolve from the working directory, then from the root.

In this repo: `bazel run //projects/sinbin:sinbin -- <command> ...` or `uv run --package sinbin sinbin ...`.

## Re-baselining

Sometimes growth is right: a vendored tree, a rule tightened to catch more, an
owner-approved exception, a measurement that moved because the feature costs what it
costs. `sinbin rebaseline RULE --reason "..."` resets the ledger to exactly what is
over the limit now and appends `# rebaseline <date> (+raised -lowered): <reason>`.

A whole-ledger rebaseline admits everything over the limit, including whatever else
crept in. To admit one exception, name it: `--only 'src/vendor/x.py'` (a site) or
`--only 'src/a.py :: float'` (one entry). Everything else keeps its ledger value and
stays over. Either way the command lists every entry it raised.

Review sees growth three ways:

1. every raised or added line in a `*.sinbin` diff is growth, and nothing else
   produces one;
2. the `# rebaseline` note says how much and why;
3. `sinbin audit --base origin/trunk` compares every changed ledger with its
   merge-base. Only rebaselines raise entries, and each note declares its `+N`, so a
   ledger that grew by more than its new notes declare was hand-edited, and fails.
   A rebaseline run over a hand edit doesn't launder it: the note measures from the
   edited file and declares `+0`. In this repo the `workspace` CI job runs the audit
   on every pull request; it needs git history, so it is not a `bazel test`.

A rebaseline is the repo owner's call, not the author's.

## Tightening in CI

A stale entry is never anyone's mistake: it means a violation was fixed and the
ledger hasn't caught up. `check` exits 3 for exactly that, and `tighten` repairs it
without ever raising anything, so CI can do it instead of failing. Where CI may push
fixes to a branch (contact-light's `tools/ci/prerun.d/`), a fixer is one line:

```sh
bazel run //projects/sinbin:sinbin -- tighten tools/sinbin/*.toml   # commit what changed
```

(With no RULE it takes every rule with a ledger, which works when the sinbin it runs
can import every rule's `python` checker.)

Concurrent branches that each fix different violations then touch different ledger
lines. As text those still conflict whenever the lines are adjacent; see Merging.

## Merging

As text, ledgers conflict a lot: two tightens of adjacent lines, two different
tightens of one line, and any two rebaselines (both append a note at the same place).
Nor can a conflict be resolved by re-scanning: the ledger also records which growth
the owner approved, which the code doesn't. So `*.sinbin` has a git merge driver
that merges the three versions entry by entry ([`merge.py`](src/sinbin/merge.py)).
For base `b`, ours `a`, theirs `t`:

| | merged |
|---|---|
| `a == t` | `a` |
| both lowered | `min(a, t)`: two fixes may be the same fix, so they aren't summed |
| otherwise | `a + t - b`: each side's change on top of the other's |

New `# rebaseline` notes from both sides are kept, ours first, once each. The merged
ledger therefore never grows past either parent by more than the other side's new
notes declare, so `audit` still passes after a merge or a rebase. The driver never
sees the code: afterwards `check` may find the ledger stale (`tighten`) or, rarely,
over (one side fixed what the other had just admitted; a person looks). A version
that doesn't parse falls back to a text merge with conflict markers.

In this repo `.gitattributes` names the driver and `tools/git/install-merge-drivers.sh`
configures it (once per checkout; it is standard library only and runs from the
source tree). Elsewhere:

```sh
echo '*.sinbin merge=sinbin' >> .gitattributes
git config merge.sinbin.driver './sinbin.zapp merge-driver %O %A %B %P'
```

Where the driver isn't configured, git merges ledgers as text, as before.

## midden

The ledger in the repo is the gate. midden, separately, can keep the history:
`sinbin export` prints one annotation per rule, shaped for midden's
`POST /v1/repos/{forge}/{owner}/{name}/commits/{sha}/annotations`:

```json
{"kind": "sinbin/ratchet@1", "key": "no-init-py", "num": 65,
 "value": {"rule": "no-init-py", "total": 65, "excess": 65, "allowed": 65, "over": 0, "stale": 0,
           "ok": true, "limit": 0, "sites": 65, "detail": "entry", "counts": {"...": 1}}}
```

`num` is the excess: how far each entry is over the limit, summed. For a deny rule
(limit 0) that is the violation count; for a size ceiling it is the overshoot rather
than the sizes, which would be mostly the limit times the number of oversize sites.
midden's `series` and timeline plot it as each rule's burn-down along trunk. `counts` is per `(site, key)` while it fits midden's
64 KiB value cap, then per site (`detail = "site"`), then omitted (`"none"`). sinbin
never talks to midden. In this repo, the `workspace` job in
`.forgejo/workflows/test.yaml` posts the export of `tools/sinbin/*.toml` on every trunk
push, through `.forgejo/actions/sinbin-export`. It records and never gates. A Python
publisher can pass `engine.annotation(engine.evaluate(rule_file, root))` straight to
a client (contact-light's `midden_client.Midden.annotate` takes these dicts).
Elsewhere, it amounts to:

```sh
sinbin export tools/sinbin/*.toml \
  | curl -fsS -H "Authorization: Bearer $MIDDEN_TOKEN" -H 'Content-Type: application/json' \
      --data-binary @- "$MIDDEN/v1/repos/tirefire/arrdem/source/commits/$GITHUB_SHA/annotations"
```

## Bazel

[`//tools/sinbin:defs.bzl`](../../tools/sinbin/defs.bzl) turns a rule plus its ledger
into a test over exactly `srcs`: sandboxed, remote-executable, cached on its inputs.

```starlark
load("//tools/sinbin:defs.bzl", "sinbin_test")

sinbin_test(name = "deny-float", rule = "deny-float.toml", srcs = glob(["src/**/*.py"]))
```

`srcs` must all come from one repository; the rule's scope matches paths relative to
it. A repo-wide rule has no package whose glob reaches every file, so
[`tree.bzl`](../../tools/sinbin/tree.bzl)'s `sinbin_tree` mirrors the checkout into
an external repository (each matching file symlinked at its own path, every
directory watched) and the test runs over that, still hermetic and cached:

```starlark
# MODULE.bazel
sinbin_tree = use_repo_rule("//tools/sinbin:tree.bzl", "sinbin_tree")
sinbin_tree(name = "sinbin_tree_init_py", dirs = ["projects", "tools"], suffixes = ["__init__.py"])

# tools/sinbin/BUILD.bazel
sinbin_test(name = "no-init-py", rule = "no-init-py.toml", srcs = ["@sinbin_tree_init_py//:files"])
```

The walk is coarse (directories and filename suffixes) and the scope does the exact
match. It skips hidden and `bazel-*` directories and doesn't read `.gitignore`.
contact-light's `rust_source_inventory` is the same mechanism.

A `python` checker's module goes in `deps`: the test builds its own sinbin that can
import it (`//projects/sinbin:module-size-example` is the worked example). A `command`
checker's tools go in `data`; it runs from the root. Repo-wide rules live in
[`tools/sinbin/`](../../tools/sinbin); package-scoped rules live with their package.

## Coverage: contact-light's ratchets

Surveyed 2026-11-24 at contact-light `0464dd671` (first survey: `879d04ef`).

| ratchet | today | as sinbin |
|---|---|---|
| `tools/lint` float crossings, num primitives, radius reps, cm units | `rust_source` scanners; JSON budget per (table, crate, pattern); exact in both directions, regenerated with `--print` | A `python` checker wrapping the existing `counts()` (in the test's `deps`), with site `table/crate` and key the pattern. At `879d04ef` the generated ledgers equalled the committed budgets entry for entry (float 117/117, primitives 64/64, radius 67/67). Built-ins alone (`regex`, `strip = "rust"`, `skip` `#[cfg(test)]`, `[site]` per crate) reproduce `as f64` for 34 of 40 crates; the rest is Bazel test-only targets, which only the adapter knows |
| `tools/lint` fixed-point order: reciprocal-first, rounded self-dot, zero literals | per-file counts over one cached Bazel inventory of production Rust (`fixed_point_ratchet`) | Reciprocal-first and zero literals: `regex`, `key = "file"` over `@cm_rust_sources` (already a `sinbin_tree`-style mirror). Rounded self-dot follows bindings: a `python` checker over the shared inventory |
| `tools/lint` retired realizers | count per (crate, symbol) | `regex`, `[site]` per crate, `key = "match"` |
| authority seams (`tools/godot`) | TOML inventory keyed (path, enclosing function); exact both ways; deletes itself at zero | `regex` with `key = "context"`, `at_zero = "retire"`. The per-kind split becomes one rule per kind |
| astrolog instruction pins | exact counts in a Rust test | `command` with `pass_files = false` printing `{"site", "key", "value"}`; `limit = 0`. A move fails until it is tightened (cheaper) or rebaselined with a reason (dearer) |
| module LOC ceilings (architecture gate) | snapshot in midden per trunk commit; a PR held to its merge-base; modules over 1200 frozen; shrinking needs no bookkeeping | A logical-LOC `python` checker with `limit = 1200`; `num` exports the overshoot. The ledger is in the repo, so a shrink must be committed, which CI tightening does without anyone noticing |
| coupled-group (cycle) ceilings | the same gate; a group is judged against the merge-base groups it overlaps | Not covered. A group's identity changes when it splits or fuses, and sinbin matches `(site, key)` exactly. This stays custom |
| wall-clock inventory | per-file counts of forbidden-time sites, held to the merge-base snapshot in midden | `regex` with `strip` and `key = "file"`. Same trade as the LOC gate |
| clock-free proof (`proven.bzl`) | tests proven clock-free; the list only grows, by machine; a demotion is a reviewed deletion | Out of scope: the dual ratchet (a floor on good things, not a ceiling on bad ones) |
| test timing bands, instruction history | noisy measurements judged against medians over trunk history | Out of scope: a ratchet needs a deterministic count. This is what commit-keyed history (midden) is for |

## Prior art

- `tools/help_test_coverage_allowlist.txt`: an allowlist with stale-entry detection
  for one hard-coded check. A `python` checker could absorb it.
- `ty_check.sh`'s `TYPED_PROJECTS` and the cleared ruff backlog: per-project
  enrolment, a coarser ratchet driven by hand.
- ruff `per-file-ignores` and sqlfluff `-- noqa`: waivers. They never expire and
  nothing forces them to shrink. A sinbin `command` rule can ratchet a linter's
  findings instead.
- contact-light's budget ratchets (above), whose exact-in-both-directions rule this
  generalises.

## Using it in another repo

sinbin depends only on `pathspec`, which is pure Python, so it ships as one
self-contained executable: every merge that changes it publishes
`https://cairn.tirefireind.us/v1/ns/tools/sinbin.zapp`. Another repository fetches
that by digest (an `http_file` with its `sha256`, so the build stays hermetic and an
upgrade is a reviewed one-line change) and runs it under any Python 3.12:

```sh
curl -fsSL -o sinbin.zapp https://cairn.tirefireind.us/v1/ns/tools/sinbin.zapp && chmod +x sinbin.zapp
./sinbin.zapp check tools/sinbin/*.toml
```

`./sinbin.zapp merge-driver` is the ledger merge driver (see Merging).

A rule with a `python` checker needs its module importable, which a zapp cannot add;
use a `command` checker there. The `sinbin_test` macro is this repository's; another
repository wraps the zapp in a test of its own.
