#!/usr/bin/env python3
"""Commit header and raw workflow skip policy for the shared guard."""

import re
import sys


PLANNING_ID = re.compile(
    r"(?<![^\W_])(?:story|epic|n?fr|uj|sm)[ \t._#-]*[0-9]+(?![^\W_])", re.IGNORECASE,
)
SKIP_MARKER = re.compile(r"\[(?:skip[ \t]+ci|ci[ \t]+skip|no[ \t]+ci|skip[ \t]+actions|actions[ \t]+skip)\]", re.IGNORECASE)
SKIP_TRAILER = re.compile(r"^[ \t]*skip-checks[ \t]*:", re.IGNORECASE | re.MULTILINE)


def allows(message: str) -> bool:
    """Check the complete raw message, including merge text."""
    return not (SKIP_MARKER.search(message) or SKIP_TRAILER.search(message))


if __name__ == "__main__":
    if sys.argv[1:] == ["--batch"]:
        import json
        items = json.loads(sys.stdin.read())
        results = [[allows(item["raw"]), not PLANNING_ID.search(item["header"])] for item in items]
        print(json.dumps(results))
    else:
        message = sys.stdin.read()
        if sys.argv[1:] == ["--header"]:
            print("false" if PLANNING_ID.search(message) else "true")
        elif not sys.argv[1:]:
            print("true" if allows(message) else "false")
        else:
            raise SystemExit("unknown commit policy check")
