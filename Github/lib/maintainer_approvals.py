"""Read the revision approvals published by CiCd for one managed repository."""

import argparse
import json
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_config import _constant, _object


def load(data: bytes, repository: str) -> frozenset[str]:
    """Validate the entire record before granting any approval."""
    try:
        record = json.loads(data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except (ValueError, RecursionError) as error:
        raise ValueError("invalid approval JSON") from error
    if (not isinstance(record, dict) or set(record) != {"repository", "approvals"}
            or record["repository"] != repository or not isinstance(record["approvals"], dict)):
        raise ValueError("expected repository and approvals for the selected module")
    for sha, login in record["approvals"].items():
        if (not re.fullmatch(r"[a-f0-9]{40}", sha) or sha == "0" * 40
                or not isinstance(login, str) or not re.fullmatch(r"[a-zA-Z0-9](?:-?[a-zA-Z0-9])*", login)):
            raise ValueError("expected a full revision and a maintainer login")
    return frozenset(record["approvals"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    args = parser.parse_args()
    try:
        load(sys.stdin.buffer.read(), args.repository)
    except ValueError as error:
        parser.error(str(error))
