"""GitHub composite entry point for the read-only post-release role."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

# Python isolated mode disables imports from the working directory. Load the
# runtime only from the same GitHub-downloaded, literal-commit action tree.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from canonical import ContractError, expect_commit, expect_members, expect_safe_integer, parse_json
from post_release import SLUG, STAGE_WORKFLOW, Verification, verify
from post_release_reads import Coordinate, NetworkReads, Reads


def _number(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or value.startswith("0") or len(value) > 16:
        raise ContractError("invalid GitHub coordinate")
    return expect_safe_integer(int(value), "GitHub coordinate", minimum=1)


def _contexts(environment: dict[str, str]) -> tuple[Verification, Coordinate]:
    workflow = f"{SLUG}/{STAGE_WORKFLOW}@refs/heads/main"
    if (
        environment["GITHUB_SERVER_URL"] != "https://github.com"
        or environment["GITHUB_API_URL"] != "https://api.github.com"
        or environment["GITHUB_REPOSITORY"] != SLUG
        or environment["GITHUB_WORKFLOW_REF"] != workflow
        or environment["GITHUB_REF"] != "refs/heads/main"
        or environment["VERIFIER_ACTION_REPOSITORY"] != "Hexalith/Hexalith.Builds"
        or environment["RUNNER_ENVIRONMENT"] != "github-hosted"
        or environment["RUNNER_OS"] != "Linux"
    ):
        raise ContractError("post-release verifier requires its fixed eligible GitHub context")

    value = expect_members(parse_json(environment["VERIFIER_RELEASE_COORDINATES"].encode("utf-8"),
                                      "Release coordinates", max_bytes=1024),
                           {"run_id", "run_attempt", "head_sha"}, "original Release")
    release = Coordinate(value["run_id"], value["run_attempt"], value["head_sha"])
    head = expect_commit(environment["GITHUB_WORKFLOW_SHA"], "verifier caller commit")
    if environment["GITHUB_SHA"] != head:
        raise ContractError("verifier caller commit differs from run head")
    run = Coordinate(_number(environment["GITHUB_RUN_ID"]), _number(environment["GITHUB_RUN_ATTEMPT"]), head)
    with Path(environment["GITHUB_EVENT_PATH"]).open("rb") as stream:
        event_data = parse_json(stream.read(1024 * 1024 + 1), "GitHub event", max_bytes=1024 * 1024)
    if event_data["repository"]["full_name"] != SLUG:
        raise ContractError("unexpected GitHub event repository")
    event = environment["GITHUB_EVENT_NAME"]
    before = None
    if event == "workflow_run":
        upstream = event_data["workflow_run"]
        if event_data["action"] != "completed" or upstream["status"] != "completed" or Coordinate(
            upstream["id"], upstream["run_attempt"], upstream["head_sha"],
        ) != release:
            raise ContractError("selected Release does not match the delivered workflow_run event")
    elif event == "push":
        if event_data["ref"] != "refs/heads/main" or event_data["after"] != head:
            raise ContractError("replay does not match the delivered push")
        before = expect_commit(event_data["before"], "replay prior base")
    return Verification(run, event, environment["VERIFIER_ACTION_REF"], before), release


def main() -> int:
    try:
        verification, release = _contexts(dict(os.environ))
        token = os.environ["VERIFIER_GITHUB_TOKEN"]
        if not token or not token.isascii() or not token.isprintable():
            raise ContractError("missing or malformed authenticated read token")
        facts = verify(Reads(NetworkReads(), token), verification, release)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError):
        facts = {"problems": ["invalid-verifier-context"]}
    facts_output = json.dumps(facts, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False)
    try:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(f"facts={facts_output}\n")
    except (OSError, KeyError):
        print("::error::Post-release fact output unavailable.")
        return 1
    if facts["problems"]:
        print("::error::Independent post-release verification did not establish all required facts.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
