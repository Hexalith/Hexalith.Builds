"""Verify exact incident clearance from the live Security ref, never a dispatch input."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess

from canonical import (ContractError, canonical_bytes, expect_asset_name, expect_commit, expect_members,
                       expect_safe_integer, expect_sha256, expect_timestamp, parse_json, sha256_bytes)
from incident_recovery import Attempt, DOCUMENT, REPOSITORY, ROOT, RELEASE_WORKFLOW, SLOTS, WORKFLOW, require
from post_release_reads import Reads


TRUST_MEMBER = "incident_clearance"
CLEARANCE_REF = "refs/heads/security/incident-clearance"
REF_PATH = ROOT + "/git/ref/heads/security/incident-clearance"
RECEIPTS = "clearances/v1"
REVOCATIONS_PATH = RECEIPTS + "/revoked-keys.json"
TRUST_SCHEMA = "hexalith.incident-clearance-trust.v1"
REVOCATIONS_SCHEMA = "hexalith.incident-clearance-revocations.v1"
RECEIPT_SCHEMA = "hexalith.incident-clearance-receipt.v1"
DOCUMENT_LIMIT = 64 * 1024
KEY_LIMIT = 256
_KEY_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_VERIFIER = Path(__file__).resolve().with_name("incident_clearance_verify.cjs")


@dataclass(frozen=True)
class Scope:
    """The immutable identity of one exact packet and the entire Release audience."""

    repository_slug: str
    repository_id: int
    owner_id: int
    visibility: str
    release: Attempt
    recovery: Attempt
    recovery_head: str
    recovery_closure_sha256: str
    candidate: str
    tag: str
    prepared_at: str
    assets: tuple[tuple[str, int, str], ...]

    def document(self) -> dict:
        return {
            "github_host": "github.com", "repository_slug": self.repository_slug,
            "repository_id": self.repository_id, "owner_id": self.owner_id,
            "audience": {"class": "github-release", "visibility": self.visibility},
            "release_run": self.release.projection(RELEASE_WORKFLOW),
            "recovery_run": self.recovery.projection(WORKFLOW),
            "recovery_head": self.recovery_head, "recovery_closure_sha256": self.recovery_closure_sha256,
            "candidate": self.candidate, "tag": self.tag, "prepared_at": self.prepared_at,
            "assets": [{"name": name, "size": size, "sha256": digest} for name, size, digest in self.assets],
        }

    @property
    def path(self) -> str:
        return f"{RECEIPTS}/{self.release.key}/{self.recovery.key}.json"

    def check_upload(self, name: str, raw: bytes) -> None:
        require(type(raw) is bytes and (name, len(raw), sha256_bytes(raw)) in self.assets,
                "current upload differs from the cleared name and bytes")


def _doc(raw: bytes, members: set[str], context: str) -> dict:
    doc = expect_members(parse_json(raw, context, max_bytes=DOCUMENT_LIMIT), members, context)
    require(canonical_bytes(doc) == raw, f"{context} is not canonical")
    return doc


def _blob(reads: Reads, tip: str, path: str) -> bytes:
    try:
        return reads.blob(REPOSITORY, tip, path, DOCUMENT_LIMIT)
    except FileNotFoundError as error:
        raise ContractError("required Security clearance blob is absent") from error


def _key(row: dict) -> tuple[str, str]:
    issuer, key_id = row["issuer"], row["key_id"]
    require(all(isinstance(value, str) and _KEY_NAME.fullmatch(value) for value in (issuer, key_id)),
            "invalid Security issuer or key ID")
    return issuer, key_id


def _base64(value, size: int, context: str) -> bytes:
    require(isinstance(value, str) and len(value) == ((size + 2) // 3) * 4, f"invalid {context}")
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError as error:
        raise ContractError(f"invalid {context}") from error
    require(len(raw) == size and base64.b64encode(raw).decode("ascii") == value, f"invalid {context}")
    return raw


def _key_entries(value, members: set[str], *, minimum: int = 0):
    require(isinstance(value, list) and minimum <= len(value) <= KEY_LIMIT, "invalid Security key inventory")
    previous = None
    for row in value:
        entry = expect_members(row, members, "Security key entry")
        key = _key(entry)
        require(previous is None or previous < key, "duplicate or unordered Security key")
        previous = key
        yield key, entry


def trust_roots(policy: dict) -> dict[tuple[str, str], str]:
    """Accept trust only from the already authenticated AD-12 policy."""
    doc = expect_members(policy.get(TRUST_MEMBER), {"schema", "keys"}, "Security trust")
    require(doc["schema"] == TRUST_SCHEMA, "unexpected Security trust schema")
    roots, materials = {}, set()
    for key, entry in _key_entries(doc["keys"], {"issuer", "key_id", "public_key"}, minimum=1):
        public = entry["public_key"]
        material = _base64(public, 32, "Ed25519 public key")
        require(material not in materials, "Security public key has multiple identities")
        materials.add(material)
        roots[key] = public
    return roots


def _tip(reads: Reads) -> str:
    ref = reads.obj(REF_PATH)
    require(ref.get("ref") == CLEARANCE_REF and isinstance(ref.get("object"), dict)
            and ref["object"].get("type") == "commit", "invalid live Security clearance ref")
    return expect_commit(ref["object"].get("sha"), "live Security clearance tip")


def _signature(public_key: str, signed: dict, signature: str) -> None:
    _base64(signature, 64, "Ed25519 signature")
    envelope = canonical_bytes({"public_key": public_key,
                                "message": base64.b64encode(canonical_bytes(signed)).decode("ascii"),
                                "signature": signature})
    environment = {"PATH": os.environ.get("PATH", os.defpath)}
    if "SystemRoot" in os.environ:
        environment["SystemRoot"] = os.environ["SystemRoot"]
    try:
        result = subprocess.run(
            ["node", str(_VERIFIER)], input=envelope, check=False, timeout=10,
            env=environment,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ContractError("packaged Security signature verifier could not complete") from error
    require(result.returncode == 0, "invalid Security receipt signature")


def _assets(value) -> None:
    require(isinstance(value, list) and 1 <= len(value) <= len(SLOTS) + 1, "invalid Security asset inventory")
    names = []
    for row in value:
        entry = expect_members(row, {"name", "size", "sha256"}, "Security asset entry")
        names.append(expect_asset_name(entry["name"], "Security asset name"))
        expect_safe_integer(entry["size"], "Security asset size")
        expect_sha256(entry["sha256"], "Security asset digest")
    require(DOCUMENT in names and names == sorted(names) and len(names) == len({name.lower() for name in names}),
            "unordered, missing or colliding Security asset names")


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(expect_timestamp(value, "Security receipt time"))


def verify(reads: Reads, roots: dict[tuple[str, str], str], scope: Scope, clock: Callable[[], datetime], *,
           expected_receipt: str | None = None, before_confirmation: Callable[[], None] | None = None) -> str:
    """Return one verified raw receipt identity, or reject changed or missing live authority."""
    tip = _tip(reads)
    raw = _blob(reads, tip, scope.path)
    status = _doc(_blob(reads, tip, REVOCATIONS_PATH), {"schema", "revoked_keys"}, "Security revocation status")
    require(status["schema"] == REVOCATIONS_SCHEMA, "unexpected Security revocation schema")
    revoked = {key for key, _ in _key_entries(status["revoked_keys"], {"issuer", "key_id"})}
    receipt = _doc(raw, {"signed", "signature"}, "Security receipt")
    signed = expect_members(receipt["signed"], {"schema", "issuer", "key_id", "decision", "issued_at", "expires_at",
                                                "scope", "scope_sha256"}, "signed Security receipt")
    require(signed["schema"] == RECEIPT_SCHEMA and signed["decision"] == "approve",
            "Security receipt does not approve preservation")
    key = _key(signed)
    require(key in roots and key not in revoked, "Security key is untrusted or revoked")
    expected_scope = scope.document()
    receipt_scope = expect_members(signed["scope"], set(expected_scope), "Security receipt scope")
    _assets(receipt_scope["assets"])
    scope_bytes = canonical_bytes(receipt_scope)
    require(scope_bytes == canonical_bytes(expected_scope)
            and sha256_bytes(scope_bytes) == expect_sha256(signed["scope_sha256"], "Security scope digest"),
            "Security receipt does not cover the exact incident and Release audience")
    identity = sha256_bytes(raw)
    require(expected_receipt is None or identity == expected_receipt, "live Security receipt was replaced")
    issued, expires = _utc(signed["issued_at"]), _utc(signed["expires_at"])
    require(_utc(scope.prepared_at) <= issued < expires and expires - issued <= timedelta(minutes=30),
            "Security receipt has an invalid lifetime")
    _signature(roots[key], signed, receipt["signature"])
    if before_confirmation is not None:
        before_confirmation()
    require(_tip(reads) == tip, "Security clearance ref changed during verification")
    now = clock()
    require(isinstance(now, datetime) and now.utcoffset() == timedelta(0) and issued <= now < expires,
            "Security receipt is not currently valid")
    return identity


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
