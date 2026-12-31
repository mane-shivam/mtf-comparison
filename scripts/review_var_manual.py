"""Read-only operator intake for private original C_VAR1 bytes.

The root operator admits independent source and rights review into the fixed
private directory. This command stores nothing and has no public output path.
"""
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import os
import re
import stat

from scrapers.var_validation import AlternateBatch, MAX_BYTES, VarValidationError, review_manual_import

ROOT_PATH = ("var", "lib", "niveshak-var-manual")
MAX_RECEIPT = 16_384
MAX_REVIEW = 262_144
MAX_SNAPSHOT = 2_000_000
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z\Z")
REVIEW_FIELDS = {"venue", "report", "session", "batch", "scope", "authorization_sha256",
                 "receipt_sha256", "last_success_sha256", "last_success_source_sha256", "prior_identities_sha256",
                 "identity_sha256", "detail_count", "selected_count", "added_symbols", "removed_symbols",
                 "added_identities", "removed_identities", "overlap_count", "expires_at"}
RECEIPT_FIELDS = {"venue", "report", "session", "batch", "source_url", "content_sha256",
                  "observed_at", "acquisition", "http_status"}
AUTHORIZATION_FIELDS = {"venue", "report", "session", "batch", "scope", "decision", "evidence_sha256",
                        "reviewed_at", "expires_at"}


def _pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise VarValidationError("duplicate receipt field")
    return obj


def _document(raw, expected=None):
    obj = json.loads(raw, object_pairs_hook=_pairs)
    if type(obj) is not dict or expected is not None and set(obj) != expected:
        raise VarValidationError("unknown document schema")
    return obj


def _stamp(value):
    if type(value) is not str or not STAMP.fullmatch(value):
        raise VarValidationError("receipt time must be canonical UTC")
    return datetime.fromisoformat(value)


def verify_bundle(review_raw, receipt_raw, original, prior_raw, prior_source_raw, authorization_raw,
                  authorization_evidence, prior_roster_raw, now):
    review = _document(review_raw, REVIEW_FIELDS)
    receipt = _document(receipt_raw, RECEIPT_FIELDS)
    authorization = _document(authorization_raw, AUTHORIZATION_FIELDS)
    for document in (review, receipt, authorization):
        if (document["venue"], document["report"]) != ("NSE_CM", "NSE_CLEARING_C_VAR1"):
            raise VarValidationError("unverified market and report")
        if type(document["batch"]) is not int:
            raise VarValidationError("unverified report batch")
    expected_day = date.fromisoformat(review["session"])
    if (expected_day.isoformat() != review["session"] or receipt["session"] != review["session"]
            or receipt["batch"] != review["batch"] or receipt["acquisition"] != "AUTHORIZED_MANUAL_ORIGINAL"
            or type(receipt["http_status"]) is not int or receipt["http_status"] != 200
            or sha256(receipt_raw).hexdigest() != review["receipt_sha256"]
            or sha256(prior_raw).hexdigest() != review["last_success_sha256"]
            or sha256(prior_source_raw).hexdigest() != review["last_success_source_sha256"]
            or sha256(prior_roster_raw).hexdigest() != review["prior_identities_sha256"]):
        raise VarValidationError("source or last-success receipt binding failed")
    rights_reviewed, rights_expires = _stamp(authorization["reviewed_at"]), _stamp(authorization["expires_at"])
    if (authorization["session"] != review["session"] or authorization["batch"] != review["batch"]
            or authorization["scope"] != review["scope"]
            or authorization["decision"] != "OWNER_PRIVATE_PROCESSING_CONFIRMED_BY_OPERATOR"
            or sha256(authorization_raw).hexdigest() != review["authorization_sha256"]
            or type(authorization_evidence) is not bytes or not 0 < len(authorization_evidence) <= MAX_SNAPSHOT
            or sha256(authorization_evidence).hexdigest() != authorization["evidence_sha256"]
            or now.utcoffset() is None or not rights_reviewed <= now < rights_expires
            or _stamp(review["expires_at"]) > rights_expires):
        raise VarValidationError("private authorization evidence or effective scope binding failed")
    reviewed = AlternateBatch(receipt["source_url"], expected_day, review["batch"],
                              receipt["content_sha256"], review["identity_sha256"],
                              review["detail_count"], review["selected_count"],
                              review["authorization_sha256"], review["receipt_sha256"],
                              review["scope"], _stamp(receipt["observed_at"]),
                              _stamp(review["expires_at"]), original)
    prior_roster = _document(prior_roster_raw, {"identities"})
    return review_manual_import(reviewed, expected_date=expected_day, expected_batch=review["batch"],
                               last_good=_document(prior_raw), last_success_source=_document(prior_source_raw),
                               prior_identities=prior_roster["identities"],
                               added_identities=review["added_identities"], removed_identities=review["removed_identities"],
                               added_symbols=review["added_symbols"], removed_symbols=review["removed_symbols"],
                               overlap_count=review["overlap_count"], now=now)


def _directory():
    if os.geteuid() != 0:
        raise PermissionError("root operator required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for component in ROOT_PATH:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            meta = os.fstat(fd)
            if meta.st_uid != 0 or stat.S_IMODE(meta.st_mode) & 0o022:
                raise PermissionError("untrusted review directory")
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise PermissionError("review directory must be private")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(root, name, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=root), "rb") as inp:
        before = os.fstat(inp.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or not 0 < before.st_size <= limit):
            raise PermissionError("invalid private receipt file")
        data = inp.read(limit+1)
        after = os.fstat(inp.fileno())
        if (len(data) != before.st_size or
                (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise VarValidationError("private receipt changed during read")
        return data


def main():
    try:
        root = _directory()
        try:
            result = verify_bundle(_read(root, "review.json", MAX_REVIEW),
                                   _read(root, "source-receipt.json", MAX_RECEIPT),
                                   _read(root, "report.dat", MAX_BYTES),
                                   _read(root, "last-success.json", MAX_SNAPSHOT),
                                   _read(root, "last-success-source.json", MAX_RECEIPT),
                                   _read(root, "authorization.json", MAX_RECEIPT),
                                   _read(root, "authorization-evidence.dat", MAX_SNAPSHOT),
                                   _read(root, "last-success-identities.json", MAX_SNAPSHOT),
                                   datetime.now(timezone.utc))
        finally:
            os.close(root)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        print("PRIVATE_VAR_MANUAL_IMPORT_HELD")
        return 1
    snapshot = result.pop("snapshot")
    result.update(date=snapshot["date"], batch=snapshot["provenance"]["batch"],
                  count=snapshot["provenance"]["selectedCount"])
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
