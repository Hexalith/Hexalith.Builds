"""Reserved-key draft storage and independent GET-only AD-15 read-back."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import quote, unquote, urlsplit

from archive_scan import RAW_LIMIT
from canonical import (ContractError, canonical_bytes, expect_asset_name, expect_commit, expect_safe_integer,
                       expect_timestamp, parse_json, sha256_bytes)
from incident_recovery import Attempt, Incident, ROOT, WORKFLOW, key, require, validate_assets
from post_release_reads import Coordinate, MAX_JSON, Reads
from publication import GITHUB_API, Transport, _github_headers


RELEASES = ROOT + "/releases"
RUN_INDEX = ROOT + "/actions/workflows/release-incident-preservation.yml/runs"
UPLOADS = "https://uploads.github.com" + RELEASES
PAGE_LIMIT = 10
ATTEMPT_LIMIT = 512
TargetCheck = Callable[[], None]
WriteGuard = Callable[[str | None, bytes, TargetCheck], None]


def _pages(reads: Reads, path: str, member: str | None = None):
    """Use fixed pagination coordinates, never a provider-supplied next URL."""
    result = []
    total = None
    join = "&" if "?" in path else "?"
    for page in range(1, PAGE_LIMIT + 1):
        response = reads.github(f"{path}{join}per_page=100&page={page}")
        parsed = parse_json(response.body, "incident inventory", max_bytes=MAX_JSON)
        rows = parsed
        if member is not None:
            require(isinstance(parsed, dict), "invalid incident inventory envelope")
            count = expect_safe_integer(parsed.get("total_count"), "incident inventory total")
            require(count < 1000 and total in (None, count), "incident inventory is too large or changed")
            total, rows = count, parsed.get(member)
        require(isinstance(rows, list) and len(rows) <= 100 and all(isinstance(row, dict) for row in rows),
                "invalid or incomplete incident inventory page")
        result.extend(rows)
        links = response.headers.get("link", "")
        if 'rel="next"' not in links:
            require(total in (None, len(result)), "incident inventory is incomplete")
            return result
        require(len(rows) == 100 and len(result) != total, "inconsistent incident inventory pagination")
    raise ContractError("incident inventory exceeds bounded pagination")


def _identity(row, field="id"):
    return expect_safe_integer(row[field], "incident inventory identity", minimum=1)


def _tag_parts(value: str) -> Attempt:
    if not isinstance(value, str):
        raise ContractError("invalid reserved tag")
    parts = value.split("-")
    require(len(parts) == 2 and all(part.isascii() and part.isdecimal() and not part.startswith("0")
                                     and len(part) <= 16 for part in parts), "invalid reserved tag")
    return Attempt(*(int(part) for part in parts))


def _rel_state(row):
    require(all(type(row[name]) is bool for name in ("draft", "prerelease", "immutable")),
            "invalid incident release metadata")
    return {name: row[name] for name in ("draft", "prerelease", "immutable")}


def prior_inventory(reads: Reads, release: Attempt, recovery: Coordinate) -> dict:
    """Account for prior workflow attempts, including those without a ref or release."""
    current = Attempt.of(recovery)
    prefix = f"release-evidence/incident/{release.key}/"
    runs = _pages(reads, RUN_INDEX, "workflow_runs")
    by_id = {_identity(row): row for row in runs}
    require(len(by_id) == len(runs) and recovery.run_id in by_id, "recovery workflow inventory is incomplete")
    number = _identity(by_id[recovery.run_id], "run_number")
    numbers = {_identity(row, "run_number") for row in runs}
    require(len(numbers) == len(runs) and number <= ATTEMPT_LIMIT
            and len({n for n in numbers if n <= number}) == number, "recovery run inventory has a missing or duplicate sequence")
    states = {}
    for run_id, row in by_id.items():
        sequence = _identity(row, "run_number")
        latest = _identity(row, "run_attempt")
        if sequence > number:
            continue
        if run_id == recovery.run_id:
            require(latest == recovery.run_attempt and row["head_sha"] == recovery.head_sha,
                    "recovery run advanced during inventory")
            latest -= 1
        require(latest <= ATTEMPT_LIMIT - len(states), "recovery attempt inventory exceeds bound")
        for attempt in range(1, latest + 1):
            selected = Attempt(run_id, attempt)
            coordinate = selected.at(row["head_sha"])
            run = reads.run(coordinate, WORKFLOW, "workflow_dispatch")
            require(_identity(run, "run_number") == sequence, "recovery attempt changed during inventory")
            states[selected.key] = {"run_id": run_id, "run_attempt": attempt, "head_sha": coordinate.head_sha,
                                    "run_number": sequence, "status": run["status"], "conclusion": run["conclusion"]}
    releases = {}
    release_ids = set()
    for row in _pages(reads, RELEASES):
        release_id = _identity(row)
        require(release_id not in release_ids, "duplicate release inventory ID")
        release_ids.add(release_id)
        tag = row["tag_name"]
        require(isinstance(tag, str), "invalid GitHub release tag")
        if not tag.lower().startswith(prefix):
            continue
        selected = _tag_parts(tag[len(prefix):])
        require(tag == prefix + selected.key and selected.key != current.key and selected.key not in releases,
                "reserved release is occupied or ambiguous")
        assets = _asset_inventory(reads, release_id, uploaded_only=False)
        releases[selected.key] = {"id": release_id, "tag_name": tag, "name": row["name"],
                                  "target_commitish": row["target_commitish"], **_rel_state(row),
                                  "assets": [{"id": item["id"], "name": name, "size": item["size"],
                                              "state": item["state"], "digest": item.get("digest")}
                                             for name, item in sorted(assets.items())]}
    refs = {}
    for row in reads.rows(f"{ROOT}/git/matching-refs/tags/{quote(prefix, safe='/')}"):
        ref = row["ref"]
        require(isinstance(ref, str) and ref.startswith("refs/tags/" + prefix), "unexpected reserved ref")
        selected = _tag_parts(ref.removeprefix("refs/tags/" + prefix))
        require(selected.key != current.key and selected.key not in refs, "reserved ref is occupied or ambiguous")
        obj = row["object"]
        require(obj["type"] in ("tag", "commit"), "invalid reserved ref object")
        refs[selected.key] = {"ref": ref, "object_type": obj["type"],
                              "object_sha": expect_commit(obj["sha"], "reserved ref object")}
    # The exact-key ref check is separate from the prefix inventory.
    current_tag = key(release, current)
    require(reads.tag(current_tag) is None, "reserved ref is already occupied")
    require(reads.obj(f"{RELEASES}/tags/{quote(current_tag, safe='')}", missing=True) is None,
            "reserved release is already occupied")
    seen = set(states) | set(releases) | set(refs)
    return {"scope": "all-earlier-recovery-workflow-attempts-and-exact-original-release-reservations",
            "attempts": [{"key": item, "run": states.get(item), "release": releases.get(item),
                          "ref": refs.get(item)} for item in sorted(seen, key=lambda value: (
                              _tag_parts(value).run_id, _tag_parts(value).run_attempt))]}


def _asset_inventory(reads: Reads, release_id: int, *, uploaded_only=True):
    rows = _pages(reads, f"{RELEASES}/{release_id}/assets")
    result, ids, names = {}, set(), set()
    for row in rows:
        asset_id = _identity(row)
        name = expect_asset_name(row["name"], "incident release asset")
        expect_safe_integer(row["size"], "incident asset size")
        require(asset_id not in ids and name.lower() not in names and row["state"] in (
            ("uploaded",) if uploaded_only else ("uploaded", "starter")), "invalid or duplicate incident asset")
        ids.add(asset_id)
        names.add(name.lower())
        result[name] = row
    return result


def _release(row, incident: Incident, *, draft: bool) -> int:
    state = _rel_state(row)
    require(row["tag_name"] == row["name"] == incident.tag and row["target_commitish"] == incident.candidate
            and state == {"draft": draft, "prerelease": True, "immutable": not draft},
            "incident release metadata differs or is not immutable")
    return _identity(row)


def _asset_identities(inventory: dict) -> dict:
    return {name: (_identity(row), row["size"], row.get("digest")) for name, row in inventory.items()}


def _exact_assets(reads: Reads, release_id: int, incident: Incident) -> dict:
    expected = dict(incident.assets)
    inventory = _asset_inventory(reads, release_id)
    require(set(inventory) == set(expected), "incident asset set differs")
    actual = {}
    for name, raw in expected.items():
        row = inventory[name]
        require(row["size"] == len(raw) and row.get("digest") in (None, "sha256:" + sha256_bytes(raw)),
                "incident asset metadata differs from cleared bytes")
        response = reads.github(f"{RELEASES}/assets/{_identity(row)}", binary=True, limit=max(1, min(len(raw), RAW_LIMIT)))
        require(response.body == raw, "incident release bytes differ")
        actual[name] = response.body
    validate_assets(incident, actual)
    return inventory


def read_back(reads: Reads, expected: Incident) -> None:
    """Independently verify using a distinct read-only credential; use no writer response or ID."""
    row = reads.obj(f"{RELEASES}/tags/{quote(expected.tag, safe='')}")
    release_id = _release(row, expected, draft=False)
    require(reads.tag(expected.tag) == expected.candidate, "preserved tag does not resolve to the original candidate")
    _exact_assets(reads, release_id, expected)


class Store:
    """A fixed host/method writer. It cannot adopt a prior ref or draft."""

    def __init__(self, reads: Reads, transport: Transport, token: str):
        self._reads, self._transport, self._token = reads, transport, token
        self._used = False

    def _send(self, method, url, payload, status, *, guard: WriteGuard, recheck_target: TargetCheck, content_type=None):
        headers = _github_headers(self._token)
        if content_type:
            headers["content-type"] = content_type
        target = urlsplit(url)
        require(target.scheme == "https" and target.netloc in ("api.github.com", "uploads.github.com"),
                "unknown incident write destination")
        name = None
        if target.netloc == "uploads.github.com":
            name = unquote(target.query.removeprefix("name="))
            require(target.query == f"name={quote(name, safe='')}", "upload target has an ambiguous asset name")
        guard(name, payload, recheck_target)
        response = self._transport.request(method, url, headers, payload)
        require(response.status == status, "reserved incident write failed; partial state retained")
        body = parse_json(response.body, "incident write response", max_bytes=MAX_JSON)
        require(isinstance(body, dict), "malformed reserved incident response")
        return body

    def write(self, incident: Incident, *, before_reserve: TargetCheck, guard: WriteGuard) -> None:
        require(not self._used, "incident writer is single-use")
        self._used = True
        tag = incident.tag
        before_reserve()

        def recheck_vacancy():
            require(all(row["tag_name"].lower() != tag.lower() for row in _pages(self._reads, RELEASES)),
                    "reserved release is already occupied")
            require(self._reads.tag(tag) is None, "reserved ref is already occupied")

        # Reserve atomically; a stale/occupied ref can never be reused. A crash
        # at this point leaves an orphan ref for the next run to inventory.
        ref = f"refs/tags/{tag}"
        reserved = self._send("POST", f"{GITHUB_API}{ROOT}/git/refs",
                              canonical_bytes({"ref": ref, "sha": incident.candidate}), 201, guard=guard,
                              recheck_target=recheck_vacancy)
        require(reserved["ref"] == ref and reserved["object"]["sha"] == incident.candidate
                and reserved["object"]["type"] == "commit", "provider did not reserve the exact incident ref")

        def recheck_ref():
            current = self._reads.obj(f"{ROOT}/git/ref/tags/{quote(tag, safe='')}")
            require(current["ref"] == ref and current["object"]["type"] == "commit"
                    and current["object"]["sha"] == incident.candidate, "reserved tag changed before mutation")

        previous_ids = set()

        def recheck_draft_creation():
            previous_releases = _pages(self._reads, RELEASES)
            require(all(row["tag_name"].lower() != tag.lower() for row in previous_releases),
                    "a release occupied the reserved tag before draft creation")
            previous_ids.update(_identity(row) for row in previous_releases)
            require(len(previous_ids) == len(previous_releases), "draft inventory has duplicate release IDs")
            recheck_ref()

        created = self._send("POST", GITHUB_API + RELEASES, canonical_bytes({
            "tag_name": tag, "name": tag, "target_commitish": incident.candidate,
            "draft": True, "prerelease": True, "make_latest": "false",
        }), 201, guard=guard, recheck_target=recheck_draft_creation)
        release_id = _release(created, incident, draft=True)
        draft = f"{RELEASES}/{release_id}"
        require(release_id not in previous_ids and not _asset_inventory(self._reads, release_id),
                "created draft is not the empty reserved target")

        def recheck_draft():
            # Observe the exact target before every mutation. These are
            # separate HTTP calls, not an atomic provider precondition.
            recheck_ref()
            require(_release(self._reads.obj(draft), incident, draft=True) == release_id,
                    "reserved draft changed before mutation")

        for name, raw in sorted(incident.assets):
            result = self._send("POST", f"{UPLOADS}/{release_id}/assets?name={quote(name, safe='')}", raw, 201,
                                guard=guard, recheck_target=recheck_draft,
                                content_type=("application/zip" if name.endswith(".zip") else "application/json"))
            require(result["name"] == name and result["state"] == "uploaded"
                    and expect_safe_integer(result["size"], "created asset size") == len(raw)
                    and result.get("digest") in (None, "sha256:" + sha256_bytes(raw)), "created incident asset differs")
        def recheck_finalization():
            inventory = _exact_assets(self._reads, release_id, incident)
            recheck_draft()
            # Asset downloads can take time. Confirm the full inventory still
            # names those verified assets before the last authority check.
            live = _asset_inventory(self._reads, release_id)
            require(_asset_identities(live) == _asset_identities(inventory),
                    "incident asset inventory changed before finalization")

        final = self._send("PATCH", f"{GITHUB_API}{draft}", canonical_bytes({"draft": False, "make_latest": "false"}), 200,
                           guard=guard, recheck_target=recheck_finalization)
        require(_release(final, incident, draft=False) == release_id, "different incident release was finalized")
