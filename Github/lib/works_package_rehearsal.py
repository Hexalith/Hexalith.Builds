"""Offline-only Works decision model. The release resolver deliberately has no dependency on this module."""
import re

OWNERS = {"Works", "CiCd", "Builds"}


def matches_fixture(resolution, policy, approvals, runs, *, delivery, tree):
    """Check applicability of already-authenticated fixture decisions. Never return release authority."""
    if (resolution.get("mode") != "create" or resolution.get("sha") != policy.get("product")
            or policy.get("delivery") != delivery or policy.get("tree") != tree
            or policy.get("workflow") != "qualification.yml" or policy.get("job") != "custom-package-inputs"
            or set(approvals) != OWNERS or any(record != policy for record in approvals.values())
            or not runs):
        return False
    for field in ("delivery", "tree", "product", "report"):
        value = policy.get(field)
        length = 64 if field == "report" else 40
        if not isinstance(value, str) or len(value) != length or re.fullmatch("[0-9a-f]+", value) is None:
            return False
    if any(type(row.get(field)) is not int or row[field] < 1
           for row in [policy, *runs] for field in ("run", "attempt")):
        return False
    # This legacy shape has no issuance order. Only the resolver's protected
    # register can establish which of several attempts was issued last.
    if len(runs) != 1:
        return False
    run = runs[0]
    checks = run.get("checks")
    if not isinstance(checks, list) or len(checks) != 1:
        return False
    expected_check = {"name": policy["job"], "report": policy["report"],
                      "status": "completed", "conclusion": "success"}
    expected_run = {key: policy[key] for key in ("product", "tree", "delivery", "workflow", "run", "attempt")}
    return run == dict(expected_run, status="completed", conclusion="success", checks=[expected_check])
