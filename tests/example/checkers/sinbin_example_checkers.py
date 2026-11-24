"""A `python` checker for the macro's own test: each module's line count, a
measurement held to a ceiling (`limit`) with oversize modules frozen in the ledger."""


def line_count(files, root, options):
    for f in files:
        yield {"path": f, "key": "lines", "value": len((root / f).read_text().splitlines())}
