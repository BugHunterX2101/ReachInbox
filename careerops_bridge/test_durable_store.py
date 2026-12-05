"""Offline protocol tests, including real processes and surviving HTTP storage.

The storage fixture simulates atomic application transactions. It is not a live
PostgreSQL, Lovable or Render durability test, and it never fetches a live source.
No production endpoint override is added: only these tests inject an opener that
maps the already validated reviewed URL to a loopback HTTP server.
"""
import copy
import hashlib
import hmac
import io
import json
import os
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import Message
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import durable_store as ds
import server


TOKEN = "synthetic-offline-token-" + "x" * 40
SOURCE = "https://example.test/fixture-jobs"
PARAMETERS = {"max_sources": 2, "resume_after_sources": [], "skip_sources": []}
HASH = ds.request_hash(PARAMETERS)


def identifier():
    return str(uuid.uuid4())


def stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sample_result():
    return {"ok": True, "items": [{"url": "https://example.test/jobs/graduate", "company": "Synthetic fixture",
            "title": "Graduate Software Engineer", "location": "London", "source_url": SOURCE,
            "extraction": "offline fixture", "checked_utc": stamp(), "status": "HOLD", "blocker": "SYNTHETIC_TEST_ONLY"}],
            "scans": [{"source": SOURCE, "status": "OK", "new": 1}], "state": {"sources": 11, "cursor": 7}}


def terminal(attempt, hashed=HASH):
    return server.result_envelope(attempt, hashed, "COMPLETE", stamp(), sample_result(), None)


class FakeResponse(io.BytesIO):
    def __init__(self, body, url, status=200, content_type="application/json", cache="no-store"):
        super().__init__(body)
        self.status, self.url = status, url
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Cache-Control"] = cache

    def geturl(self):
        return self.url


class TransportTests(unittest.TestCase):
    def make(self, payload, attempt, **kwargs):
        client = ds.DurableStore(ds.REVIEWED_STORE_URL, TOKEN)
        raw = payload if isinstance(payload, bytes) else ds.canonical_json(payload).encode("utf-8")
        response = FakeResponse(raw, kwargs.pop("url", ds.REVIEWED_STORE_URL + "/" + attempt), **kwargs)
        client._opener = Mock()
        client._opener.open.return_value = response
        return client

    def test_configuration_is_exact_and_never_allows_an_alternate_destination(self):
        for bad in ["", ds.REVIEWED_STORE_URL + "/", ds.REVIEWED_STORE_URL + "?x=1", ds.REVIEWED_STORE_URL + "#x",
                    ds.REVIEWED_STORE_URL.replace("https:", "http:"), ds.REVIEWED_STORE_URL.replace("https://", "https://user@"),
                    ds.REVIEWED_STORE_URL.replace(".app/", ".app:443/"), "https://example.test/api/public/python-bridge-attempts"]:
            with self.subTest(url=bad), self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_STORE_CONFIG_REQUIRED"):
                ds.DurableStore(bad, TOKEN)
        for bad in ["", "short", TOKEN + "\r\nHeader: value"]:
            with self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_STORE_AUTH_REQUIRED"):
                ds.DurableStore(ds.REVIEWED_STORE_URL, bad)

    def test_unicode_hash_matches_javascript_key_order_golden_and_preserves_array_order(self):
        # This literal is JSON.stringify with explicitly inserted request keys.
        expected = '{"max_sources":2,"resume_after_sources":["https://example.test/é","https://example.test/工程"],"skip_sources":["https://example.test/á","https://example.test/β"]}'
        params = json.loads(expected)
        self.assertEqual(ds.canonical_json(params), expected)
        self.assertEqual(ds.request_hash(params), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        # Also checked with Node's JSON.stringify and crypto SHA-256, not a
        # Python-only round trip. The image does not require a Node runtime.
        self.assertEqual(ds.request_hash(params), "1c3c75a8b717a65b27b319c9585e3039d04e02ae5129abaf7e257e2b5849ceb4")
        self.assertEqual(server.collection_parameters(2, params["skip_sources"], params["resume_after_sources"]), params)
        for key in ["resume_after_sources", "skip_sources"]:
            changed = {**params, key: list(reversed(params[key]))}
            self.assertNotEqual(ds.request_hash(params), ds.request_hash(changed))

    def test_exact_terminal_preserves_full_cursor_and_utf8(self):
        attempt = identifier()
        value = terminal(attempt)
        value["result"]["items"][0]["title"] = "Ingénieur diplômé"
        client = self.make(value, attempt, cache="private, no-store")
        self.assertEqual(client.read(attempt, HASH), value)
        call = client._opener.open.call_args
        request = call.args[0]
        self.assertEqual((request.method, request.full_url, request.data), ("GET", ds.REVIEWED_STORE_URL + "/" + attempt, None))
        self.assertEqual(request.get_header("X-careerops-token"), TOKEN)
        self.assertEqual(ds.STORE_TIMEOUT, 12.0)
        self.assertEqual(call.kwargs, {"timeout": ds.STORE_TIMEOUT})

    def test_claim_response_is_exact_boolean_and_only_started_can_grant_work(self):
        attempt, execution = identifier(), identifier()
        started = server.result_envelope(attempt, HASH, "STARTED", error_code=None)
        correct = {"schema": ds.CLAIM_SCHEMA, "claimed": True, "envelope": started}
        for bad in [{**correct, "extra": True}, {**correct, "claimed": 1}, {**correct, "claimed": "true"},
                    {**correct, "schema": "other"}, {**correct, "envelope": terminal(attempt)},
                    {**correct, "envelope": {**started, "request_sha256": "0" * 64}},
                    {**correct, "envelope": {**started, "attempt_id": identifier()}}]:
            client = self.make(bad, attempt)
            with self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_RESPONSE_INVALID"):
                client.claim(attempt, execution, PARAMETERS, HASH)
            self.assertEqual(client._opener.open.call_count, 1)
        client = self.make(correct, attempt)
        self.assertEqual(client.claim(attempt, execution, PARAMETERS, HASH), correct)
        sent = ds.strict_json(client._opener.open.call_args.args[0].data)
        self.assertEqual(sent, {"operation": "claim", "execution_id": execution, "request": PARAMETERS, "request_sha256": HASH})

    def test_read_of_valid_original_hash_reports_parameter_conflict(self):
        attempt = identifier()
        client = self.make(terminal(attempt), attempt)
        with self.assertRaises(ds.DurableStoreError) as caught:
            client.read(attempt, "0" * 64)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "ATTEMPT_PARAMETERS_CHANGED"))

    def test_read_rejects_wrong_http_content_type_url_cache_size_or_json(self):
        attempt = identifier()
        value = terminal(attempt)
        cases = [(value, {"status": 201}), (value, {"content_type": "text/html"}),
                 (value, {"url": "https://example.test/redirect"}), (value, {"cache": "max-age=60"}),
                 (b"x" * (ds.ENVELOPE_BYTES + 1), {}), (b'{"state":"STARTED","state":"COMPLETE"}', {}),
                 (b'{"number":NaN}', {}), (b'\xff', {}), (b'{"token":"' + TOKEN.encode() + b'"}', {})]
        for body, kwargs in cases:
            client = self.make(body, attempt, **kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_RESPONSE_INVALID") as caught:
                client.read(attempt)
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertEqual(client._opener.open.call_count, 1)

    def test_envelope_states_records_association_timestamps_and_extra_fields_are_strict(self):
        attempt = identifier()
        good = terminal(attempt)
        mutations = [lambda v: v.update(extra=1), lambda v: v.update(state="DONE"),
                     lambda v: v.update(completed_utc="2030-01-01T00:00:00Z"),
                     lambda v: v.update(request_sha256=HASH.upper()), lambda v: v["result"].update(extra=1),
                     lambda v: v["result"]["state"].update(cursor=11), lambda v: v["result"]["state"].update(cursor=True),
                     lambda v: v["result"]["items"][0].update(status="READY"),
                     lambda v: v["result"]["items"][0].update(contact_email="synthetic@example.test"),
                     lambda v: v["result"]["items"][0].update(source_url="https://example.test/unscanned"),
                     lambda v: v["result"]["items"][0].update(checked_utc="bad"),
                     lambda v: v["result"]["items"][0].update(url="http://localhost/private"),
                     lambda v: v["result"]["scans"][0].update(status="BLOCKED"),
                     lambda v: v["result"]["scans"].extend([copy.deepcopy(v["result"]["scans"][0])] * 2),
                     lambda v: v["result"]["items"].extend([copy.deepcopy(v["result"]["items"][0])] * 3)]
        for mutate in mutations:
            bad = copy.deepcopy(good)
            mutate(bad)
            with self.assertRaises(ds.InvalidEnvelope):
                ds.validate_envelope(bad, attempt, HASH)
        unavailable = server.result_envelope(attempt)
        self.assertEqual(ds.validate_envelope(unavailable, attempt, HASH), unavailable)
        with self.assertRaises(ds.InvalidEnvelope):
            ds.validate_envelope({**unavailable, "request_sha256": HASH}, attempt)
        started = server.result_envelope(attempt, HASH, "STARTED", error_code=None)
        with self.assertRaises(ds.InvalidEnvelope):
            ds.validate_envelope({**started, "completed_utc": stamp()}, attempt)

    def test_new_counts_require_emitted_items_from_the_same_successful_scan(self):
        attempt = identifier()
        good = terminal(attempt)
        second_source = "https://example.test/second-fixture-jobs"
        cases = []

        missing = copy.deepcopy(good)
        missing["result"]["items"] = []
        cases.append(("positive count without items", missing))

        inflated = copy.deepcopy(good)
        inflated["result"]["scans"][0]["new"] = 3
        cases.append(("count exceeds emitted items", inflated))

        for status in ("BLOCKED", "TIMEOUT", "ERROR"):
            failed = copy.deepcopy(missing)
            failed["result"]["scans"][0]["status"] = status
            cases.append(("failed source claims new items: " + status, failed))

        borrowed = copy.deepcopy(good)
        borrowed["result"]["scans"][0]["new"] = 0
        borrowed["result"]["scans"].append({"source": second_source, "status": "OK", "new": 1})
        cases.append(("one source borrows another source's item", borrowed))

        duplicated = copy.deepcopy(good)
        duplicated["result"]["scans"].append(copy.deepcopy(duplicated["result"]["scans"][0]))
        cases.append(("duplicate successful scan", duplicated))

        for label, value in cases:
            with self.subTest(case=label):
                with self.assertRaises(ds.InvalidEnvelope):
                    ds.validate_envelope(value, attempt, HASH)
                client = self.make(value, attempt)
                with self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_RESPONSE_INVALID"):
                    client.read(attempt, HASH)
                self.assertEqual(client._opener.open.call_count, 1)

    def test_new_count_bounds_preserve_empty_existing_partial_and_capped_receipts(self):
        attempt = identifier()
        good = terminal(attempt)
        second_source = "https://example.test/second-fixture-jobs"
        cases = [("new item", good)]

        existing = copy.deepcopy(good)
        existing["result"]["scans"][0]["new"] = 0
        cases.append(("existing item", existing))

        empty = copy.deepcopy(existing)
        empty["result"]["items"] = []
        cases.append(("successful empty scan", empty))

        for status in ("BLOCKED", "TIMEOUT", "ERROR"):
            partial = copy.deepcopy(good)
            partial["result"]["scans"].append({"source": second_source, "status": status, "new": 0})
            cases.append(("successful source alongside " + status, partial))

        capped = copy.deepcopy(good)
        second_item = copy.deepcopy(capped["result"]["items"][0])
        second_item.update(url="https://example.test/jobs/second", source_url=second_source)
        third_item = {**second_item, "url": "https://example.test/jobs/third"}
        capped["result"]["items"].extend([second_item, third_item])
        capped["result"]["scans"].append({"source": second_source, "status": "OK", "new": 2})
        cases.append(("three-item cap across two sources", capped))

        mixed = copy.deepcopy(capped)
        mixed["result"]["scans"][1]["new"] = 1
        cases.append(("new and existing items from one source", mixed))

        for label, value in cases:
            with self.subTest(case=label):
                self.assertEqual(ds.validate_envelope(value, attempt, HASH), value)
                client = self.make(value, attempt)
                self.assertEqual(client.read(attempt, HASH), value)
                self.assertEqual(client._opener.open.call_count, 1)

    def test_utf8_size_is_measured_as_bytes_and_finalization_requires_exact_saved_envelope(self):
        attempt = identifier()
        invalid = {**terminal(attempt), "overflow": "é" * 32768}
        with self.assertRaisesRegex(ds.InvalidEnvelope, "COLLECTION_RESULT_LIMIT"):
            ds.validate_envelope(invalid, attempt)
        value = terminal(attempt)
        changed = copy.deepcopy(value)
        changed["result"]["state"]["cursor"] = 8
        client = self.make(changed, attempt)
        with self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_RESULT_CONFLICT"):
            client.finalize(attempt, identifier(), value)
        client = self.make(value, attempt)
        with self.assertRaisesRegex(ds.DurableStoreError, "DURABLE_REQUEST_LIMIT"):
            client._request("POST", attempt, {"operation": "claim", "oversize": "x" * ds.WIRE_BYTES})
        client._opener.open.assert_not_called()

    def test_http_errors_never_return_or_log_upstream_credentials_and_never_retry(self):
        attempt = identifier()
        for status in [302, 400, 401, 403, 409, 410, 413, 429, 500, 503]:
            client = ds.DurableStore(ds.REVIEWED_STORE_URL, TOKEN)
            client._opener = Mock()
            client._opener.open.side_effect = HTTPError(ds.REVIEWED_STORE_URL, status, TOKEN, {}, io.BytesIO(TOKEN.encode()))
            with self.assertRaises(ds.DurableStoreError) as caught:
                client.read(attempt)
            self.assertNotIn(TOKEN, str(caught.exception))
            self.assertEqual(caught.exception.uncertain, status >= 500)
            self.assertEqual(client._opener.open.call_count, 1)
            if status == 401:
                self.assertEqual((caught.exception.status, caught.exception.code), (401, "DURABLE_STORE_UNAUTHORIZED"))


class MappedResponse:
    def __init__(self, response, url):
        self.response, self.url = response, url
        self.status, self.headers = response.status, response.headers

    def geturl(self):
        return self.url

    def read(self, count):
        return self.response.read(count)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.response.close()


class FixtureOpener:
    """Test-only transport; production still validates the fixed HTTPS base."""
    def __init__(self, origin):
        self.origin = origin
        self.opener = build_opener(ProxyHandler({}), ds.NoRedirect())

    def open(self, request, timeout):
        suffix = request.full_url.removeprefix(ds.REVIEWED_STORE_URL)
        if not suffix.startswith("/") or request.full_url != ds.REVIEWED_STORE_URL + suffix:
            raise AssertionError("Unexpected production destination")
        mapped = Request(self.origin + "/store" + suffix, data=request.data, headers=dict(request.header_items()), method=request.method)
        return MappedResponse(self.opener.open(mapped, timeout=timeout), request.full_url)


class FixtureState:
    def __init__(self):
        self.lock = threading.RLock()
        self.rows, self.proofs, self.expired = {}, {}, set()
        self.limit, self.writes, self.source_calls = 1000, 0, 0
        self.operations = []
        self.drop_claim, self.drop_finalize, self.fail_read = set(), set(), set()
        self.skip_finalize_commit, self.redirect_claim, self.invalid_claim = set(), set(), set()
        self.source_entered, self.source_release = threading.Event(), threading.Event()
        self.source_release.set()
        self.redirect_hits = 0

    def approve(self, attempt, parameters=None, owner="owner-1", age=0, valid=True):
        parameters = copy.deepcopy(PARAMETERS if parameters is None else parameters)
        with self.lock:
            self.proofs[attempt] = {"owner": owner, "hash": ds.request_hash(parameters), "request": parameters,
                                    "created": time.time() - age, "valid": valid}

    def apply(self, method, attempt, body):
        with self.lock:
            operation = "read" if method == "GET" else body.get("operation")
            self.operations.append((attempt, operation))
            row = self.rows.get(attempt)
            # Authentication already ran in StorageHandler. An absent durable
            # row has no result to disclose and must not create a claim/proof.
            if operation == "read" and row is None:
                return 200, server.result_envelope(attempt), None
            proof = self.proofs.get(attempt)
            if not proof or proof["owner"] != "owner-1" or not proof["valid"]:
                return 403, {"error": "FORBIDDEN"}, None
            if operation == "read":
                if row["envelope"]["request_sha256"] != proof["hash"] or ds.request_hash(proof["request"]) != proof["hash"]:
                    return 403, {"error": "FORBIDDEN"}, None
                if attempt in self.fail_read:
                    return 503, {"error": "UNAVAILABLE"}, None
                return 200, copy.deepcopy(row["envelope"]) if row and attempt not in self.expired else server.result_envelope(attempt), None
            if operation == "claim":
                if set(body) != {"operation", "execution_id", "request", "request_sha256"} or not ds.valid_uuid(body["execution_id"]):
                    return 400, {"error": "INVALID"}, None
                if body["request"] != proof["request"] or body["request_sha256"] != proof["hash"]:
                    return 409, {"error": "CHANGED"}, None
                if row:
                    envelope = server.result_envelope(attempt) if attempt in self.expired else copy.deepcopy(row["envelope"])
                    return 200, {"schema": ds.CLAIM_SCHEMA, "claimed": False, "envelope": envelope}, None
                if not -5 <= time.time() - proof["created"] <= 300:
                    return 410, {"error": "EXPIRED"}, None
                if sum(key not in self.expired for key in self.rows) >= self.limit:
                    return 429, {"error": "CAPACITY"}, None
                if attempt in self.redirect_claim:
                    return 302, {"error": "REDIRECT"}, None
                envelope = server.result_envelope(attempt, proof["hash"], "STARTED", error_code=None)
                self.rows[attempt] = {"execution": body["execution_id"], "envelope": copy.deepcopy(envelope)}
                self.writes += 1
                response = {"schema": ds.CLAIM_SCHEMA, "claimed": True, "envelope": envelope}
                if attempt in self.invalid_claim:
                    response["claimed"] = "true"
                return 200, response, "drop" if attempt in self.drop_claim else None
            if operation == "finalize":
                if set(body) != {"operation", "execution_id", "envelope"}:
                    return 400, {"error": "INVALID"}, None
                try:
                    ds.validate_envelope(body["envelope"], attempt, proof["hash"])
                except ds.InvalidEnvelope:
                    return 400, {"error": "INVALID"}, None
                if not row or row["execution"] != body["execution_id"] or body["envelope"]["state"] not in ("COMPLETE", "FAILED"):
                    return 409, {"error": "CONFLICT"}, None
                if row["envelope"]["state"] != "STARTED":
                    if row["envelope"] != body["envelope"]:
                        return 409, {"error": "CONFLICT"}, None
                elif attempt not in self.skip_finalize_commit:
                    row["envelope"] = copy.deepcopy(body["envelope"])
                    self.writes += 1
                return 200, copy.deepcopy(row["envelope"]), "drop" if attempt in self.drop_finalize else None
            return 400, {"error": "INVALID"}, None


class StorageHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body):
        raw = ds.canonical_json(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if status == 302:
            self.send_header("Location", "/redirect-target")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_store(self, method):
        state = self.server.fixture
        if not hmac.compare_digest(self.headers.get("X-CareerOps-Token", ""), TOKEN):
            return self.reply(401, {"error": "UNAUTHORIZED"})
        attempt = self.path.removeprefix("/store/")
        if not self.path.startswith("/store/") or not ds.valid_uuid(attempt):
            return self.reply(400, {"error": "INVALID"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= ds.WIRE_BYTES:
                return self.reply(413, {"error": "LIMIT"})
            body = ds.strict_json(self.rfile.read(length)) if method == "POST" else None
            if method == "POST" and not isinstance(body, dict):
                raise ValueError()
        except ValueError:
            return self.reply(400, {"error": "INVALID"})
        status, response, mode = state.apply(method, attempt, body)
        if mode == "drop":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        self.reply(status, response)

    def do_GET(self):
        state = self.server.fixture
        if self.path == "/fixture-source":
            with state.lock:
                state.source_calls += 1
            state.source_entered.set()
            if not state.source_release.wait(5):
                return self.reply(503, {"error": "FIXTURE_TIMEOUT"})
            return self.reply(200, sample_result())
        if self.path == "/redirect-target":
            state.redirect_hits += 1
            return self.reply(200, {"error": "UNEXPECTED_FOLLOW"})
        self.handle_store("GET")

    def do_POST(self):
        self.handle_store("POST")


CHILD = r'''
import json, os
from pathlib import Path
from http.server import ThreadingHTTPServer
from urllib.request import ProxyHandler, build_opener
import durable_store as ds
import server
from test_durable_store import FixtureOpener
origin = os.environ["TEST_STORAGE_ORIGIN"]
def client():
    store = ds.from_environment()
    store._opener = FixtureOpener(origin)
    return store
def collect(*args):
    with build_opener(ProxyHandler({})).open(origin + "/fixture-source", timeout=4) as response:
        return json.load(response)
server.durable_client = client
server._collect_admitted = collect
server.DB_PATH = Path(os.environ["CAREEROPS_DB"])
server.init_db()
http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
print(json.dumps({"port": http.server_port}), flush=True)
http.serve_forever()
'''


class ProcessDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.state = FixtureState()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), StorageHandler)
        self.http.fixture = self.state
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.origin = "http://127.0.0.1:" + str(self.http.server_port)
        self.processes = []
        self.backend = self.start_backend()

    def start_backend(self, database=None):
        database = database or Path(self.folder.name) / (identifier() + ".sqlite")
        env = {**os.environ, "CAREEROPS_DB": str(database), "CAREEROPS_BRIDGE_TOKEN": TOKEN,
               "CAREEROPS_DURABLE_STORE_URL": ds.REVIEWED_STORE_URL, "TEST_STORAGE_ORIGIN": self.origin,
               "PYTHONDONTWRITEBYTECODE": "1"}
        process = subprocess.Popen([sys.executable, "-u", "-c", CHILD], cwd=Path(__file__).parent, env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(process)
        if not select.select([process.stdout], [], [], 5)[0]:
            process.kill()
            self.fail("Backend fixture did not start")
        line = process.stdout.readline()
        if not line:
            self.fail("Backend fixture exited: " + process.stderr.read())
        return {"process": process, "origin": "http://127.0.0.1:" + str(json.loads(line)["port"]), "database": Path(database)}

    def stop_backend(self, backend):
        backend["process"].kill()
        backend["process"].wait(timeout=3)

    def tearDown(self):
        self.state.source_release.set()
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=3)
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)
        self.folder.cleanup()

    def call(self, path, payload=None, token=TOKEN, backend=None):
        backend = backend or self.backend
        raw = ds.canonical_json(payload).encode() if payload is not None else None
        request = Request(backend["origin"] + path, data=raw, headers={"X-CareerOps-Token": token, "Content-Type": "application/json"},
                          method="POST" if payload is not None else "GET")
        try:
            with build_opener(ProxyHandler({}), ds.NoRedirect()).open(request, timeout=6) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def collect(self, attempt, backend=None, **changes):
        return self.call("/v1/collect", {"attempt_id": attempt, **PARAMETERS, **changes}, backend=backend)

    def client(self):
        client = ds.DurableStore(ds.REVIEWED_STORE_URL, TOKEN)
        client._opener = FixtureOpener(self.origin)
        return client

    def test_real_http_legacy_selector_and_duplicate_headers_preserve_authority_and_no_writes(self):
        attempt, execution = identifier(), identifier()
        legacy = terminal(attempt)
        with sqlite3.connect(self.backend["database"]) as conn:
            conn.execute("INSERT INTO collection_attempts VALUES(?,?,?,?,?,?,?)",
                         (attempt, HASH, "COMPLETE", time.time(), time.time(), ds.canonical_json(legacy), None))
        self.state.approve(attempt)
        durable = copy.deepcopy(legacy)
        durable["result"]["state"]["cursor"] = 8
        client = self.client()
        client.claim(attempt, execution, PARAMETERS, HASH)
        client.finalize(attempt, execution, durable)
        before = self.backend["database"].read_bytes()
        rows, writes = copy.deepcopy(self.state.rows), self.state.writes
        operations = list(self.state.operations)

        def read(values=(), token=TOKEN):
            conn = HTTPConnection("127.0.0.1", int(self.backend["origin"].rsplit(":", 1)[1]), timeout=3)
            try:
                conn.putrequest("GET", "/v1/collection-results/" + attempt)
                conn.putheader("X-CareerOps-Token", token)
                for value in values:
                    conn.putheader("X-CareerOps-Result-Authority", value)
                conn.endheaders()
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        self.assertEqual(read(["legacy-1.4"]), (200, legacy))
        self.assertEqual(read(["legacy-1.4"], token="wrong")[0], 403)
        self.assertEqual(read(["unknown"])[0], 400)
        self.assertEqual(read(["legacy-1.4", "legacy-1.4"])[0], 400)
        self.assertEqual(self.state.operations, operations)
        self.assertEqual(read(), (200, durable))
        self.assertEqual(self.state.operations, operations + [(attempt, "read")])
        self.assertEqual(self.backend["database"].read_bytes(), before)
        self.assertEqual((self.state.rows, self.state.writes, self.state.source_calls), (rows, writes, 0))

    def test_complete_survives_kill_restart_and_deleted_local_database_without_extra_source_io(self):
        attempt = identifier()
        self.state.approve(attempt)
        status, original = self.collect(attempt)
        self.assertEqual((status, original["state"], self.state.source_calls), (200, "COMPLETE", 1))
        digest = hashlib.sha256(ds.canonical_json(original).encode()).hexdigest()
        self.stop_backend(self.backend)
        for path in Path(self.folder.name).iterdir():
            path.unlink()
        self.backend = self.start_backend()
        self.assertEqual(self.call("/v1/collection-results/" + attempt), (200, original))
        self.assertEqual(self.collect(attempt), (200, original))
        self.assertEqual(self.collect(attempt, max_sources=1)[0], 409)
        self.assertEqual((self.state.source_calls, self.state.writes), (1, 2))
        self.assertEqual(original["result"]["state"], {"sources": 11, "cursor": 7})
        self.assertEqual(hashlib.sha256(ds.canonical_json(self.state.rows[attempt]["envelope"]).encode()).hexdigest(), digest)

    def test_two_backend_processes_can_only_grant_one_execution(self):
        attempt = identifier()
        self.state.approve(attempt)
        second = self.start_backend()
        with ThreadPoolExecutor(max_workers=2) as pool:
            answers = list(pool.map(lambda backend: self.collect(attempt, backend), [self.backend, second]))
        self.assertTrue(all(status == 200 and result["state"] in ("STARTED", "COMPLETE") for status, result in answers))
        self.assertEqual((self.state.source_calls, self.state.writes), (1, 2))
        self.assertEqual(self.state.rows[attempt]["envelope"]["state"], "COMPLETE")

    def test_crash_after_claim_stays_incomplete_and_replay_never_rescans(self):
        attempt = identifier()
        self.state.approve(attempt)
        self.state.source_release.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.collect, attempt)
            self.assertTrue(self.state.source_entered.wait(3))
            self.stop_backend(self.backend)
            self.state.source_release.set()
            with self.assertRaises(Exception):
                future.result(timeout=2)
        self.backend = self.start_backend()
        self.assertEqual(self.collect(attempt)[1]["state"], "STARTED")
        self.assertEqual(self.call("/v1/collection-results/" + attempt)[1]["state"], "STARTED")
        self.assertEqual((self.state.source_calls, self.state.writes), (1, 1))

    def test_changed_request_during_admission_returns_409_without_second_source(self):
        attempt = identifier()
        self.state.approve(attempt)
        self.state.source_release.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.collect, attempt)
            try:
                self.assertTrue(self.state.source_entered.wait(3))
                self.assertEqual(self.collect(attempt, max_sources=1)[0], 409)
                self.assertEqual(self.collect(attempt)[1]["state"], "STARTED")
            finally:
                self.state.source_release.set()
            self.assertEqual(future.result(timeout=3)[1]["state"], "COMPLETE")
        self.assertEqual((self.state.source_calls, self.state.writes), (1, 2))

    def test_lost_claim_ack_never_uses_readback_as_permission_to_scan(self):
        attempt = identifier()
        self.state.approve(attempt)
        self.state.drop_claim.add(attempt)
        self.assertEqual(self.collect(attempt)[0], 503)
        self.assertEqual(self.state.operations, [(attempt, "claim")])
        self.assertEqual((self.state.source_calls, self.state.writes), (0, 1))
        self.assertEqual(self.collect(attempt)[1]["state"], "STARTED")
        self.assertEqual(self.state.source_calls, 0)

    def test_lost_finalize_ack_resolves_exact_complete_by_one_get_and_never_writes_failed(self):
        attempt = identifier()
        self.state.approve(attempt)
        self.state.drop_finalize.add(attempt)
        status, result = self.collect(attempt)
        self.assertEqual((status, result["state"]), (200, "COMPLETE"))
        self.assertEqual(self.state.operations, [(attempt, "claim"), (attempt, "finalize"), (attempt, "read")])
        self.assertEqual(result, self.state.rows[attempt]["envelope"])
        self.assertEqual((self.state.source_calls, self.state.writes), (1, 2))

    def test_unresolved_finalize_is_explicit_and_does_not_retry_or_overwrite(self):
        for committed in [True, False]:
            attempt = identifier()
            self.state.approve(attempt)
            self.state.drop_finalize.add(attempt)
            if committed:
                self.state.fail_read.add(attempt)
            else:
                self.state.skip_finalize_commit.add(attempt)
            status, result = self.collect(attempt)
            self.assertEqual((status, result["error"]), (503, "DURABLE_FINALIZE_UNRESOLVED"))
            self.assertEqual([op for target, op in self.state.operations if target == attempt], ["claim", "finalize", "read"])
            self.assertEqual(self.state.rows[attempt]["envelope"]["state"], "COMPLETE" if committed else "STARTED")
        self.assertEqual(self.state.source_calls, 2)

    def test_terminal_finalization_is_immutable_and_execution_bound(self):
        attempt, execution = identifier(), identifier()
        self.state.approve(attempt)
        client = self.client()
        self.assertTrue(client.claim(attempt, execution, PARAMETERS, HASH)["claimed"])
        self.assertFalse(client.claim(attempt, execution, PARAMETERS, HASH)["claimed"])
        value = terminal(attempt)
        self.assertEqual(client.finalize(attempt, execution, value), value)
        self.assertEqual(client.finalize(attempt, execution, value), value)
        failed = server.result_envelope(attempt, HASH, "FAILED", value["completed_utc"], error_code="TEST_FAILURE")
        changed_time = {**value, "completed_utc": "2025-01-01T00:00:00Z"}
        changed_cursor = copy.deepcopy(value)
        changed_cursor["result"]["state"]["cursor"] = 8
        for wrong_execution, changed in [(identifier(), value), (execution, failed), (execution, changed_time), (execution, changed_cursor)]:
            if changed is changed_time:
                changed["result"] = {**changed["result"], "items": [],
                                     "scans": [{**scan, "new": 0} for scan in changed["result"]["scans"]]}
            with self.assertRaises(ds.DurableStoreError) as caught:
                client.finalize(attempt, wrong_execution, changed)
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual((self.state.rows[attempt]["envelope"], self.state.writes, self.state.source_calls), (value, 2, 0))

    def test_auth_owner_original_proof_and_freshness_fail_before_write_or_source(self):
        attempt = identifier()
        self.state.approve(attempt)
        self.assertEqual(self.call("/v1/collect", {"attempt_id": attempt}, token="wrong")[0], 403)
        self.assertEqual(self.call("/v1/collect", {"attempt_id": attempt}, token="é" * 40)[0], 403)
        self.assertEqual(self.state.operations, [])
        self.assertEqual(self.call("/v1/collect", {"max_sources": 2})[0], 400)
        for options, expected in [({"owner": "wrong-owner"}, 403), ({"valid": False}, 403), ({"age": 301}, 410), ({"age": -10}, 410)]:
            target = identifier()
            self.state.approve(target, **options)
            self.assertEqual(self.collect(target)[0], expected)
        self.assertEqual(self.collect(identifier())[0], 403)
        self.assertEqual((self.state.writes, self.state.source_calls), (0, 0))
        client = self.client()
        client._token = "wrong-token-" + "y" * 40
        with self.assertRaises(ds.DurableStoreError) as caught:
            client.claim(attempt, identifier(), PARAMETERS, HASH)
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "DURABLE_STORE_UNAUTHORIZED"))
        self.assertEqual((self.state.writes, self.state.source_calls), (0, 0))

    def test_unknown_and_expired_gets_do_not_create_clean_or_change_any_record(self):
        known, unknown = identifier(), identifier()
        self.state.approve(known)
        self.collect(known)
        self.state.expired.add(known)
        before, writes = copy.deepcopy(self.state.rows), self.state.writes
        proofs = copy.deepcopy(self.state.proofs)
        self.assertNotIn(unknown, self.state.rows)
        self.assertNotIn(unknown, self.state.proofs)
        operations = list(self.state.operations)
        self.assertEqual(self.call("/v1/collection-results/" + unknown, token="wrong")[0], 403)
        self.assertEqual(self.state.operations, operations)
        for attempt in [known, unknown]:
            self.assertEqual(self.call("/v1/collection-results/" + attempt), (200, server.result_envelope(attempt)))
        self.assertEqual((self.state.rows, self.state.writes, self.state.source_calls), (before, writes, 1))
        self.assertEqual(self.state.proofs, proofs)

    def test_known_get_rejects_missing_or_contradictory_original_proof_without_mutation(self):
        attempt = identifier()
        self.state.approve(attempt)
        self.assertEqual(self.collect(attempt)[1]["state"], "COMPLETE")
        original = copy.deepcopy(self.state.proofs[attempt])
        before, writes = copy.deepcopy(self.state.rows), self.state.writes
        cases = [None, {**original, "owner": "wrong-owner"}, {**original, "valid": False},
                 {**original, "hash": "0" * 64}, {**original, "request": {**PARAMETERS, "max_sources": 1}}]
        for proof in cases:
            with self.subTest(proof=proof):
                if proof is None:
                    self.state.proofs.pop(attempt, None)
                else:
                    self.state.proofs[attempt] = proof
                proofs = copy.deepcopy(self.state.proofs)
                self.assertEqual(self.call("/v1/collection-results/" + attempt),
                                 (403, {"ok": False, "error": "DURABLE_STORE_FORBIDDEN"}))
                self.assertEqual((self.state.rows, self.state.writes, self.state.source_calls), (before, writes, 1))
                self.assertEqual(self.state.proofs, proofs)

    def test_capacity_race_in_two_processes_is_serialized_and_fails_closed(self):
        attempts = [identifier(), identifier()]
        for attempt in attempts:
            self.state.approve(attempt)
        self.state.limit = 1
        second = self.start_backend()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.collect, attempt, backend) for attempt, backend in zip(attempts, [self.backend, second])]
            statuses = [future.result(timeout=5)[0] for future in futures]
        self.assertEqual(sorted(statuses), [200, 429])
        self.assertEqual((len(self.state.rows), self.state.writes, self.state.source_calls), (1, 2, 1))

    def test_redirect_and_ambiguous_claim_response_never_grant_work(self):
        redirected, invalid = identifier(), identifier()
        for attempt in [redirected, invalid]:
            self.state.approve(attempt)
        self.state.redirect_claim.add(redirected)
        self.state.invalid_claim.add(invalid)
        self.assertEqual(self.collect(redirected)[0], 503)
        self.assertEqual(self.collect(invalid)[0], 503)
        self.assertEqual((self.state.redirect_hits, self.state.source_calls), (0, 0))
        self.assertEqual(self.state.operations, [(redirected, "claim"), (invalid, "claim")])
        self.assertEqual(self.state.rows[invalid]["envelope"]["state"], "STARTED")


if __name__ == "__main__":
    unittest.main()
