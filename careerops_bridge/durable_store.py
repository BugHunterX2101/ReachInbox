"""Narrow, authenticated client for the reviewed private attempt store.

No database credential, arbitrary destination, retry or SQLite fallback exists
here. The application server owns the original owner/preflight validation and
atomic first-writer transaction. Only its exact claimed=True response grants
source work to this process.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import uuid
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler


REVIEWED_STORE_URL = "https://project--0d06e559-25fb-4f73-96d6-73be86b5d8c8-dev.lovable.app/api/public/python-bridge-attempts"
ENVELOPE_SCHEMA = "careerops.python-bridge.collection-result/v1"
CLAIM_SCHEMA = "careerops.python-bridge.durable-claim/v1"
ENVELOPE_BYTES = 65_536
WIRE_BYTES = 71_680
STORE_TIMEOUT = 12.0  # bounded cold-start budget for owner-private authenticated store; no retries
ENVELOPE_KEYS = {"schema", "attempt_id", "request_sha256", "state", "completed_utc", "result", "error_code"}
ITEM_KEYS = {"url", "company", "title", "location", "source_url", "extraction", "checked_utc", "status", "blocker"}


class DurableStoreError(Exception):
    """Only fixed safe codes leave the transport boundary."""

    def __init__(self, code="DURABLE_STORE_UNAVAILABLE", status=503, uncertain=False):
        super().__init__(code)
        self.code, self.status, self.uncertain = code, status, uncertain


class InvalidEnvelope(ValueError):
    pass


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def strict_json(raw):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("DUPLICATE_JSON_KEY")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError("NONFINITE_JSON")

    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=invalid_constant)


def valid_uuid(value):
    try:
        parsed = uuid.UUID(value) if isinstance(value, str) else None
        return (parsed is not None and str(parsed) == value and parsed.variant == uuid.RFC_4122
                and parsed.version in range(1, 9))
    except (ValueError, AttributeError):
        return False


def request_hash(parameters):
    return hashlib.sha256(canonical_json(parameters).encode("utf-8")).hexdigest()


def _utc(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT") from None


def _public_url(value, limit=2048):
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        u = urlsplit(value)
        return (u.scheme == "https" and u.hostname not in (None, "", "localhost")
                and u.username is None and u.password is None and u.port in (None, 443)
                and not u.fragment and re.fullmatch(r"[a-z0-9.-]+", u.hostname or "") is not None
                and not re.fullmatch(r"\d+(\.\d+){0,3}", u.hostname or "")
                and not (u.hostname or "").endswith((".localhost", ".local", ".internal", ".lan")))
    except ValueError:
        return False


def _text(value, maximum):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= maximum
            and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value))


def validate_envelope(value, attempt_id, expected_hash=None):
    """Check the full bounded wire record; never accept a count-only result."""
    try:
        raw = canonical_json(value).encode("utf-8")
    except (ValueError, TypeError, UnicodeError):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT") from None
    if len(raw) > ENVELOPE_BYTES:
        raise InvalidEnvelope("COLLECTION_RESULT_LIMIT")
    if (not isinstance(value, dict) or set(value) != ENVELOPE_KEYS
            or value["schema"] != ENVELOPE_SCHEMA or not valid_uuid(attempt_id)
            or value["attempt_id"] != attempt_id):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    state, hashed = value["state"], value["request_sha256"]
    if state == "UNAVAILABLE":
        if (hashed is not None or value["completed_utc"] is not None or value["result"] is not None
                or value["error_code"] != "RESULT_UNAVAILABLE"):
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        return value
    if (state not in ("STARTED", "COMPLETE", "FAILED") or not isinstance(hashed, str)
            or re.fullmatch(r"[0-9a-f]{64}", hashed) is None
            or (expected_hash is not None and not hmac.compare_digest(hashed, expected_hash))):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    if state == "STARTED":
        if any(value[k] is not None for k in ("completed_utc", "result", "error_code")):
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        return value
    completed = _utc(value["completed_utc"])
    if (completed - datetime.now(timezone.utc)).total_seconds() > 5:
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    if state == "FAILED":
        if (value["result"] is not None or not isinstance(value["error_code"], str)
                or re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", value["error_code"]) is None):
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        return value
    result = value["result"]
    if (value["error_code"] is not None or not isinstance(result, dict)
            or set(result) != {"ok", "items", "scans", "state"} or result["ok"] is not True
            or not isinstance(result["items"], list) or len(result["items"]) > 3
            or not isinstance(result["scans"], list) or len(result["scans"]) > 2):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    cursor = result["state"]
    if (not isinstance(cursor, dict) or set(cursor) != {"sources", "cursor"}
            or type(cursor["sources"]) is not int or not 1 <= cursor["sources"] <= 10000
            or type(cursor["cursor"]) is not int or not 0 <= cursor["cursor"] < cursor["sources"]):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    scans, new_counts = {}, {}
    for scan in result["scans"]:
        if (not isinstance(scan, dict) or set(scan) != {"source", "status", "new"}
                or not _public_url(scan["source"], 300) or scan["source"] in scans
                or scan["status"] not in ("OK", "BLOCKED", "TIMEOUT", "ERROR")
                or type(scan["new"]) is not int or not 0 <= scan["new"] <= 3):
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        scans[scan["source"]] = scan["status"]
        new_counts[scan["source"]] = scan["new"]
    seen, item_counts = set(), {}
    for item in result["items"]:
        if (not isinstance(item, dict) or set(item) != ITEM_KEYS or item["status"] != "HOLD"
                or not _public_url(item["url"]) or item["url"] in seen
                or not _public_url(item["source_url"], 300) or scans.get(item["source_url"]) != "OK"
                or any(not _text(item[key], size) for key, size in
                       (("company", 220), ("title", 220), ("location", 200), ("extraction", 100), ("blocker", 1000)))):
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        if (_utc(item["checked_utc"]) - completed).total_seconds() > 5:
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        seen.add(item["url"])
        source = item["source_url"]
        item_counts[source] = item_counts.get(source, 0) + 1
    # The collector increments `new` only for jobs emitted in this receipt,
    # after deduplication and the three-item cap. Existing jobs may be emitted
    # with new=0, so require an upper bound, not equality. Counts from another
    # source cannot support this source, and failed scans cannot claim new jobs.
    if any(count > item_counts.get(source, 0) for source, count in new_counts.items()):
        raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DurableStore:
    def __init__(self, base_url, token):
        if base_url != REVIEWED_STORE_URL:
            raise DurableStoreError("DURABLE_STORE_CONFIG_REQUIRED")
        if not isinstance(token, str) or len(token) < 32 or re.search(r"[\r\n]", token):
            raise DurableStoreError("DURABLE_STORE_AUTH_REQUIRED")
        self.base_url, self._token = base_url, token
        self._opener = build_opener(NoRedirect(), ProxyHandler())

    def _request(self, method, attempt_id, payload=None):
        if not valid_uuid(attempt_id):
            raise ValueError("INVALID_ATTEMPT_ID")
        raw = canonical_json(payload).encode("utf-8") if payload is not None else None
        if raw is not None and len(raw) > WIRE_BYTES:
            raise DurableStoreError("DURABLE_REQUEST_LIMIT", 413)
        url = self.base_url + "/" + attempt_id
        request = Request(url, data=raw, method=method, headers={
            "X-CareerOps-Token": self._token, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self._opener.open(request, timeout=STORE_TIMEOUT) as response:
                if response.status != 200 or response.geturl() != url:
                    raise DurableStoreError("DURABLE_RESPONSE_INVALID")
                if response.headers.get_content_type() != "application/json":
                    raise DurableStoreError("DURABLE_RESPONSE_INVALID")
                if "no-store" not in {part.strip() for part in response.headers.get("Cache-Control", "").lower().split(",")}:
                    raise DurableStoreError("DURABLE_RESPONSE_INVALID")
                limit = WIRE_BYTES if payload and payload.get("operation") == "claim" else ENVELOPE_BYTES
                body = response.read(limit + 1)
                if len(body) > limit or self._token.encode("utf-8") in body:
                    raise DurableStoreError("DURABLE_RESPONSE_INVALID")
                try:
                    return strict_json(body.decode("utf-8"))
                except (ValueError, UnicodeError, RecursionError):
                    raise DurableStoreError("DURABLE_RESPONSE_INVALID") from None
        except HTTPError as exc:
            # Never print or parse upstream error text: it may contain credentials.
            status = exc.code
            exc.close()
            code = {401: "DURABLE_STORE_UNAUTHORIZED", 403: "DURABLE_STORE_FORBIDDEN", 409: "ATTEMPT_PARAMETERS_CHANGED",
                    410: "DURABLE_PREFLIGHT_EXPIRED", 413: "DURABLE_REQUEST_LIMIT",
                    429: "ATTEMPT_CAPACITY_REACHED"}.get(status, "DURABLE_STORE_UNAVAILABLE")
            raise DurableStoreError(code, status if status in (401, 403, 409, 410, 413, 429) else 503,
                                    uncertain=status >= 500) from None
        except (URLError, OSError, HTTPException):
            raise DurableStoreError(uncertain=True) from None

    def read(self, attempt_id, expected_hash=None):
        value = self._request("GET", attempt_id)
        try:
            validate_envelope(value, attempt_id)
        except InvalidEnvelope:
            raise DurableStoreError("DURABLE_RESPONSE_INVALID") from None
        if (expected_hash is not None and value["state"] != "UNAVAILABLE"
                and not hmac.compare_digest(value["request_sha256"], expected_hash)):
            raise DurableStoreError("ATTEMPT_PARAMETERS_CHANGED", 409)
        return value

    def claim(self, attempt_id, execution_id, parameters, hashed):
        if not valid_uuid(execution_id) or request_hash(parameters) != hashed:
            raise ValueError("INVALID_DURABLE_CLAIM")
        value = self._request("POST", attempt_id, {"operation": "claim", "execution_id": execution_id,
                                                   "request": parameters, "request_sha256": hashed})
        if (not isinstance(value, dict) or set(value) != {"schema", "claimed", "envelope"}
                or value["schema"] != CLAIM_SCHEMA or type(value["claimed"]) is not bool):
            raise DurableStoreError("DURABLE_RESPONSE_INVALID")
        try:
            validate_envelope(value["envelope"], attempt_id, hashed)
        except InvalidEnvelope:
            raise DurableStoreError("DURABLE_RESPONSE_INVALID") from None
        if value["claimed"] and value["envelope"]["state"] != "STARTED":
            raise DurableStoreError("DURABLE_RESPONSE_INVALID")
        return value

    def finalize(self, attempt_id, execution_id, envelope):
        if not valid_uuid(execution_id):
            raise ValueError("INVALID_EXECUTION_ID")
        validate_envelope(envelope, attempt_id)
        if envelope["state"] not in ("COMPLETE", "FAILED"):
            raise InvalidEnvelope("INVALID_COLLECTION_RESULT")
        value = self._request("POST", attempt_id, {"operation": "finalize", "execution_id": execution_id,
                                                   "envelope": envelope})
        try:
            validate_envelope(value, attempt_id, envelope["request_sha256"])
        except InvalidEnvelope:
            raise DurableStoreError("DURABLE_RESPONSE_INVALID") from None
        if canonical_json(value) != canonical_json(envelope):
            raise DurableStoreError("DURABLE_RESULT_CONFLICT", 409)
        return value


def from_environment():
    return DurableStore(os.environ.get("CAREEROPS_DURABLE_STORE_URL", ""), os.environ.get("CAREEROPS_BRIDGE_TOKEN", ""))
