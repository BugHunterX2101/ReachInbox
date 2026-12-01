"""Offline handler/admission regressions plus explicit legacy SQLite readback."""
import contextlib
import copy
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

import server
import durable_store


TOKEN = "offline-test-token-" + "x" * 40
EMPTY = {"ok": True, "items": [], "scans": [], "state": {"sources": 2, "cursor": 0}}


def identifier():
    return str(uuid.uuid4())


def handler(path, payload=None, token=TOKEN, writer=None, extra_headers=()):
    item = server.Handler.__new__(server.Handler)
    raw = json.dumps(payload).encode() if payload is not None else b""
    item.path = path
    item.headers = Message()
    for key, value in [("Content-Length", str(len(raw))), ("X-CareerOps-Token", token), *extra_headers]:
        item.headers[key] = value
    item.rfile = io.BytesIO(raw)
    item.wfile = writer or io.BytesIO()
    item.send_response = Mock()
    item.send_header = Mock()
    item.end_headers = Mock()
    return item


def invoke(path, payload=None, token=TOKEN, method="POST", extra_headers=()):
    item = handler(path, payload, token, extra_headers=extra_headers)
    (item.do_GET if method == "GET" else item.do_POST)()
    return item.send_response.call_args.args[0], json.loads(item.wfile.getvalue())


class MemoryStore:
    """Unit-test store only; real cross-process/HTTP cases live in the other suite."""
    def __init__(self):
        self.rows, self.expired, self.limit = {}, set(), 1000
        self.lock = threading.RLock()

    def read(self, attempt, expected_hash=None):
        with self.lock:
            row = self.rows.get(attempt)
            if row and expected_hash and row["hash"] != expected_hash:
                raise durable_store.DurableStoreError("ATTEMPT_PARAMETERS_CHANGED", 409)
            if row is None or attempt in self.expired:
                return server.result_envelope(attempt)
            return copy.deepcopy(row["envelope"])

    def claim(self, attempt, execution, request, hashed):
        with self.lock:
            if attempt in self.rows:
                if self.rows[attempt]["hash"] != hashed:
                    raise durable_store.DurableStoreError("ATTEMPT_PARAMETERS_CHANGED", 409)
                envelope = (server.result_envelope(attempt) if attempt in self.expired
                            else copy.deepcopy(self.rows[attempt]["envelope"]))
                return {"schema": durable_store.CLAIM_SCHEMA, "claimed": False, "envelope": envelope}
            if len(self.rows) >= self.limit:
                raise durable_store.DurableStoreError("ATTEMPT_CAPACITY_REACHED", 429)
            self.rows[attempt] = {"hash": hashed, "execution": execution,
                                  "envelope": server.result_envelope(attempt, hashed, "STARTED", error_code=None)}
            return {"schema": durable_store.CLAIM_SCHEMA, "claimed": True,
                    "envelope": copy.deepcopy(self.rows[attempt]["envelope"])}

    def finalize(self, attempt, execution, envelope):
        with self.lock:
            durable_store.validate_envelope(envelope, attempt)
            row = self.rows[attempt]
            if row["execution"] != execution or row["hash"] != envelope["request_sha256"]:
                raise durable_store.DurableStoreError("DURABLE_RESULT_CONFLICT", 409)
            if row["envelope"]["state"] != "STARTED" and row["envelope"] != envelope:
                raise durable_store.DurableStoreError("DURABLE_RESULT_CONFLICT", 409)
            row["envelope"] = copy.deepcopy(envelope)
            return copy.deepcopy(envelope)


class RecoveryFixture(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = MemoryStore()
        self.patches = [patch.object(server, "durable_client", return_value=self.store), patch.object(server, "DB_PATH", Path(self.folder.name) / "bridge.sqlite"),
                        patch.object(server, "OPERATION_ADMISSION", threading.Lock()),
                        patch.object(server, "MODEL_PROBE_ACTIVE", False),
                        patch.object(server, "AGENT_PROBE_ACTIVE", False),
                        patch.dict(os.environ, {"CAREEROPS_BRIDGE_TOKEN": TOKEN, "ENABLE_AGENT_REACH_PUBLIC": "true"})]
        for item in self.patches:
            item.start()
        server.init_db()

    def tearDown(self):
        self.assertFalse(server.OPERATION_ADMISSION.locked(), "Worker admission was not released")
        for item in reversed(self.patches):
            item.stop()
        self.folder.cleanup()

    def records(self):
        return copy.deepcopy([self.store.rows[k] for k in sorted(self.store.rows)])


class RecoveryTests(RecoveryFixture):
    def test_source_error_logs_keep_safe_failure_code_without_response_text(self):
        source = ("Synthetic", "HTML", "", "https://example.test/jobs")
        for message, expected in [("RESPONSE_LIMIT", "RESPONSE_LIMIT"), ("FEED_SCHEMA_INVALID", "FEED_SCHEMA_INVALID"),
                                  ("Private remote response body", "ValueError")]:
            log = io.StringIO()
            with patch.object(server, "scan_source", side_effect=ValueError(message)), contextlib.redirect_stdout(log):
                result = server.safe_scan(source)
            record = json.loads(log.getvalue())
            self.assertEqual(result, ("ERROR", []))
            self.assertEqual((record["event"], record["code"], record["error_type"]), ("source_scan_error", expected, "ValueError"))
            self.assertNotIn("Private remote response body", log.getvalue())

    def test_unbound_collection_is_rejected_without_source_or_store_write(self):
        with patch.object(server, "_collect_admitted") as collect:
            self.assertEqual(invoke("/v1/collect", {"max_sources": 1})[0], 400)
        collect.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_completed_result_is_saved_before_http_write_and_replayed_byte_exactly(self):
        attempt = identifier()
        request = {"attempt_id": attempt, "max_sources": 2, "skip_sources": ["https://example.test/é"], "resume_after_sources": []}
        written = []
        class LostResponse:
            def write(inner, raw):
                self.assertEqual(self.store.rows[attempt]["envelope"]["state"], "COMPLETE")
                self.assertEqual(server.canonical_json(self.store.rows[attempt]["envelope"]).encode(), raw)
                written.append(raw)
                raise BrokenPipeError("Synthetic lost HTTP response")
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            first = handler("/v1/collect", request, writer=LostResponse())
            first.do_POST()
            second = handler("/v1/collection-results/" + attempt)
            second.do_GET()
            third = handler("/v1/collect", request)
            third.do_POST()
        self.assertEqual(second.wfile.getvalue(), written[0])
        self.assertEqual(third.wfile.getvalue(), written[0])
        self.assertEqual(collect.call_count, 1)
        canonical = '{"max_sources":2,"resume_after_sources":[],"skip_sources":["https://example.test/é"]}'
        result = json.loads(written[0])
        self.assertEqual(result["request_sha256"], hashlib.sha256(canonical.encode()).hexdigest())
        self.assertEqual(result["result"], EMPTY)
        with sqlite3.connect(server.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM collection_attempts").fetchone()[0], 0)

    def test_parameter_changes_including_order_conflict_without_scanning(self):
        attempt = identifier()
        request = {"attempt_id": attempt, "max_sources": 2, "skip_sources": ["a", "b"]}
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            self.assertEqual(invoke("/v1/collect", request)[0], 200)
            for change in [{"max_sources": 1}, {"skip_sources": ["b", "a"]}, {"resume_after_sources": ["old"]}]:
                self.assertEqual(invoke("/v1/collect", {**request, **change}), (409, {"ok": False, "error": "ATTEMPT_PARAMETERS_CHANGED"}))
            self.assertEqual(collect.call_count, 1)

    def test_failure_is_saved_and_same_attempt_never_rescans(self):
        attempt = identifier()
        with patch.object(server, "_collect_admitted", side_effect=RuntimeError("Private remote response must not leak")) as collect:
            first = server.collect_attempt(attempt, 1)
            second = server.collect_attempt(attempt, 1)
        self.assertEqual(first, second)
        self.assertEqual((first["state"], first["error_code"], first["result"]), ("FAILED", "RUNTIMEERROR", None))
        self.assertEqual(collect.call_count, 1)

    def test_lost_finalization_ack_reads_once_without_second_finalize(self):
        attempt = identifier()
        original = self.store.finalize
        def lost_ack(*args):
            original(*args)
            raise durable_store.DurableStoreError(uncertain=True)
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect, \
             patch.object(self.store, "finalize", side_effect=lost_ack) as save, \
             patch.object(self.store, "read", wraps=self.store.read) as read:
            result = server.collect_attempt(attempt, 1)
        self.assertEqual(result["state"], "COMPLETE")
        self.assertEqual((collect.call_count, save.call_count, read.call_count), (1, 1, 1))

    def test_unwritten_finalize_leaves_started_without_rescan_or_local_fallback(self):
        attempt = identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect, \
             patch.object(self.store, "finalize", side_effect=durable_store.DurableStoreError(uncertain=True)) as finalize:
            with self.assertRaisesRegex(durable_store.DurableStoreError, "DURABLE_FINALIZE_UNRESOLVED"):
                server.collect_attempt(attempt, 1)
            self.assertEqual(server.collect_attempt(attempt, 1)["state"], "STARTED")
            self.assertEqual((collect.call_count, finalize.call_count), (1, 1))
        with sqlite3.connect(server.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM collection_attempts").fetchone()[0], 0)

    def test_lost_claim_response_does_not_start_sources_or_get_permission(self):
        original = self.store.claim
        def lost(*args):
            original(*args)
            raise durable_store.DurableStoreError(uncertain=True)
        with patch.object(self.store, "claim", side_effect=lost) as claim, \
             patch.object(self.store, "read", wraps=self.store.read) as read, \
             patch.object(server, "_collect_admitted") as collect:
            self.assertEqual(invoke("/v1/collect", {"attempt_id": identifier()})[0], 503)
        self.assertEqual(claim.call_count, 1)
        read.assert_not_called()
        collect.assert_not_called()
        self.assertEqual(len(self.records()), 1)

    def test_oversized_or_invalid_output_becomes_failed_not_a_prefix(self):
        for value, code in [({**EMPTY, "oversize": "x" * 65536}, "COLLECTION_RESULT_LIMIT"),
                            ({**EMPTY, "extra": True}, "INVALID_COLLECTION_RESULT")]:
            with patch.object(server, "_collect_admitted", return_value=value):
                result = server.collect_attempt(identifier(), 1)
            self.assertEqual((result["state"], result["error_code"], result["result"]), ("FAILED", code, None))

    def test_unknown_and_expired_gets_are_read_only(self):
        attempt = identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY):
            server.collect_attempt(attempt, 1)
        self.store.expired.add(attempt)
        before = copy.deepcopy(self.store.rows)
        for target in [attempt, identifier()]:
            self.assertEqual(invoke("/v1/collection-results/" + target, method="GET")[1]["state"], "UNAVAILABLE")
        self.assertEqual(self.store.rows, before)
        with self.assertRaises(durable_store.DurableStoreError):
            server.collect_attempt(attempt, 2)

    def test_capacity_fails_closed_and_does_not_evict_existing_results(self):
        self.store.limit = 1
        attempt = identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            old = server.collect_attempt(attempt, 1)
            before = self.records()
            status, data = invoke("/v1/collect", {"attempt_id": identifier(), "max_sources": 1})
            self.assertEqual((status, data["error"]), (429, "ATTEMPT_CAPACITY_REACHED"))
            self.assertEqual(self.records(), before)
            self.assertEqual(server.collect_attempt(attempt, 1), old)
            self.assertEqual(collect.call_count, 1)

    def test_restart_and_empty_local_database_preserve_remote_started_and_complete(self):
        first, second = identifier(), identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            completed = server.collect_attempt(first, 1)
            params = server.collection_parameters(1)
            self.store.claim(second, identifier(), params, durable_store.request_hash(params))
            server.DB_PATH.unlink()
            server.init_db()
            self.assertEqual(server.collect_attempt(second, 1)["state"], "STARTED")
            self.assertEqual(server.collection_result(first), completed)
            self.assertEqual(collect.call_count, 1)

    def test_durable_configuration_failure_does_not_fall_back_to_legacy_record(self):
        attempt = identifier()
        original = self.seed_legacy(attempt)
        with patch.object(server, "durable_client", side_effect=durable_store.DurableStoreError("DURABLE_STORE_CONFIG_REQUIRED")):
            self.assertEqual(invoke("/v1/collection-results/" + attempt, method="GET")[0], 503)
            self.assertEqual(invoke("/v1/collect", {"attempt_id": attempt})[0], 503)
            self.assertEqual(invoke("/v1/legacy-collection-results/" + attempt, method="GET"), (200, original))

    def seed_legacy(self, attempt):
        hashed = durable_store.request_hash(server.collection_parameters(1))
        envelope = server.result_envelope(attempt, hashed, "COMPLETE", server.timestamp(), EMPTY, None)
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("INSERT INTO collection_attempts VALUES(?,?,?, ?,?,?,?)", (attempt, hashed, "COMPLETE", time.time(), time.time(), server.canonical_json(envelope), None))
        return envelope

    def test_legacy_get_is_exact_authenticated_and_read_only(self):
        attempt = identifier()
        saved = self.seed_legacy(attempt)
        before = server.DB_PATH.read_bytes()
        with patch.object(server, "durable_client", side_effect=AssertionError("Legacy reads cannot use remote store")):
            self.assertEqual(invoke("/v1/legacy-collection-results/" + attempt, method="GET"), (200, saved))
            self.assertEqual(invoke("/v1/legacy-collection-results/" + attempt, token="wrong", method="GET")[0], 403)
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("UPDATE collection_attempts SET completed_epoch=?", (time.time() - server.COLLECTION_RESULT_SECONDS - 1,))
        before = server.DB_PATH.read_bytes()
        self.assertEqual(invoke("/v1/legacy-collection-results/" + attempt, method="GET")[1]["state"], "UNAVAILABLE")
        self.assertEqual(server.DB_PATH.read_bytes(), before)

    def test_original_path_explicit_legacy_authority_is_authenticated_exact_and_read_only(self):
        attempt = identifier()
        saved = self.seed_legacy(attempt)
        before = server.DB_PATH.read_bytes()
        selected = [("X-CareerOps-Result-Authority", "legacy-1.4")]
        with patch.object(server, "durable_client") as remote, patch.object(server, "_collect_admitted") as collect:
            self.assertEqual(invoke("/v1/collection-results/" + attempt, method="GET", extra_headers=selected), (200, saved))
            self.assertEqual(invoke("/v1/collection-results/" + identifier(), method="GET", extra_headers=selected)[1]["state"], "UNAVAILABLE")
            self.assertEqual(invoke("/v1/collection-results/" + attempt, token="wrong", method="GET", extra_headers=selected)[0], 403)
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        self.assertEqual(self.records(), [])
        remote.assert_not_called()
        collect.assert_not_called()

    def test_original_path_without_selector_stays_durable_even_with_known_legacy_record(self):
        attempt = identifier()
        self.seed_legacy(attempt)
        before = server.DB_PATH.read_bytes()
        with patch.object(server, "legacy_collection_result") as legacy, patch.object(self.store, "read", wraps=self.store.read) as read:
            self.assertEqual(invoke("/v1/collection-results/" + attempt, method="GET"), (200, server.result_envelope(attempt)))
        read.assert_called_once_with(attempt, None)
        legacy.assert_not_called()
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        self.assertEqual(self.records(), [])

    def test_unknown_or_duplicate_authority_rejects_before_either_store(self):
        header = "X-CareerOps-Result-Authority"
        cases = [[(header, value)] for value in ["", "durable-1.5", "Legacy-1.4", "legacy-1.4 ", "legacy-1.4, legacy-1.4"]]
        cases += [[(header, "legacy-1.4"), (header, "legacy-1.4")],
                  [(header, "legacy-1.4"), (header.lower(), "legacy-1.4")],
                  [(header, "unknown"), (header, "legacy-1.4")]]
        with patch.object(server, "durable_client") as remote, patch.object(server, "attempt_database") as local:
            for prefix in ["/v1/collection-results/", "/v1/legacy-collection-results/"]:
                for extra in cases:
                    self.assertEqual(invoke(prefix + identifier(), method="GET", extra_headers=extra),
                                     (400, {"ok": False, "error": "bad_request"}))
                self.assertEqual(invoke(prefix + identifier(), token="wrong", method="GET", extra_headers=cases[-1])[0], 403)
        remote.assert_not_called()
        local.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_missing_legacy_database_and_schema_reads_do_not_create_or_write(self):
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("DROP TABLE collection_attempts")
        before = server.DB_PATH.read_bytes()
        self.assertEqual(invoke("/v1/legacy-collection-results/" + identifier(), method="GET")[1]["state"], "UNAVAILABLE")
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        server.DB_PATH.unlink()
        self.assertEqual(invoke("/v1/legacy-collection-results/" + identifier(), method="GET")[1]["state"], "UNAVAILABLE")
        self.assertFalse(server.DB_PATH.exists())

    def test_legacy_corrupt_record_is_safe_failure_without_writes_or_reexecution(self):
        attempt = identifier()
        self.seed_legacy(attempt)
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("UPDATE collection_attempts SET response_json=? WHERE attempt_id=?", ("not-json", attempt))
        before = server.DB_PATH.read_bytes()
        with patch.object(server, "_collect_admitted") as collect, patch.object(server, "durable_client") as remote:
            status, result = invoke("/v1/legacy-collection-results/" + attempt, method="GET")
        self.assertEqual((status, result["state"], result["error_code"]), (200, "FAILED", "RESULT_RECORD_INVALID"))
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        collect.assert_not_called()
        remote.assert_not_called()

    def test_legacy_restart_semantics_remain_separate_from_durable_state(self):
        attempt = identifier()
        original = self.seed_legacy(attempt)
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("UPDATE collection_attempts SET state='STARTED',completed_epoch=NULL,response_json=NULL WHERE attempt_id=?", (attempt,))
        before = server.DB_PATH.read_bytes()
        status, result = invoke("/v1/legacy-collection-results/" + attempt, method="GET")
        self.assertEqual((status, result["state"], result["completed_utc"], result["error_code"]), (200, "STARTED", None, None))
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        server.init_db()
        status, result = invoke("/v1/legacy-collection-results/" + attempt, method="GET")
        self.assertEqual((status, result["state"], result["error_code"]), (200, "FAILED", "PROCESS_RESTARTED"))
        self.assertEqual(result["request_sha256"], original["request_sha256"])
        self.assertEqual(self.records(), [])

    def test_auth_and_invalid_uuid_reject_before_storage(self):
        for path in ["/v1/collection-results/", "/v1/legacy-collection-results/"]:
            with patch.object(server, "durable_client") as client, patch.object(server, "attempt_database") as local:
                self.assertEqual(invoke(path + identifier(), token="wrong", method="GET")[0], 403)
                for value in ["bad", identifier().upper(), identifier() + "?other=true", "../collect", uuid.uuid4().hex,
                              "00000000-0000-0000-0000-000000000000", "12345678-1234-0123-8123-123456789abc"]:
                    self.assertEqual(invoke(path + value, method="GET")[0], 400)
                client.assert_not_called()
                local.assert_not_called()

    def test_invalid_requests_have_no_attempt_or_discovery(self):
        with patch.object(server, "_collect_admitted") as collect:
            for data in [{"attempt_id": "bad"}, {"attempt_id": identifier(), "max_sources": 3},
                         {"attempt_id": identifier(), "skip_sources": ["x"] * 33},
                         {"attempt_id": identifier(), "resume_after_sources": ["x"] * 3},
                         {"attempt_id": identifier(), "new_target": "https://example.test"}]:
                self.assertEqual(invoke("/v1/collect", data)[0], 400)
            collect.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_actual_collection_still_limits_sources_and_items_in_attempt_payload(self):
        from test_parser_repair import FEED, posting
        payload = {"jobs": [posting(index) for index in range(1, 14)]}
        with patch.object(server, "SOURCE_INVENTORY", (FEED,)), patch.object(server, "get_json", return_value=payload) as fetch:
            result = server.collect_attempt(identifier(), 1)
        self.assertEqual(result["state"], "COMPLETE")
        self.assertEqual((len(result["result"]["items"]), len(result["result"]["scans"]), fetch.call_count), (3, 1, 1))
        self.assertTrue(all(item["status"] == "HOLD" for item in result["result"]["items"]))


class SharedAdmissionTests(RecoveryFixture):
    def test_inflight_attempt_replays_started_and_rejects_other_work_without_queueing(self):
        entered, finish = threading.Event(), threading.Event()
        attempt = identifier()
        outputs = []
        def scan(*args):
            entered.set()
            self.assertTrue(finish.wait(2))
            return "OK", []
        with patch.object(server, "safe_scan", side_effect=scan) as scanning, patch.object(server, "ollama_ready", return_value=True):
            thread = threading.Thread(target=lambda: outputs.append(server.collect_attempt(attempt, 1)))
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertEqual(invoke("/v1/collect", {"attempt_id": attempt, "max_sources": 1})[1]["state"], "STARTED")
                self.assertEqual(invoke("/v1/collection-results/" + attempt, method="GET")[1]["state"], "STARTED")
                for path, data in [("/v1/collect", {"attempt_id": identifier(), "max_sources": 1}),
                                   ("/v1/agent-probe", {}), ("/v1/model-probe", {})]:
                    started = time.monotonic()
                    self.assertEqual(invoke(path, data)[0], 429)
                    self.assertLess(time.monotonic() - started, 0.25)
                self.assertEqual(len(self.records()), 1)
                with patch.object(server, "installed", return_value=True), patch.object(server.shutil, "which", return_value="synthetic"):
                    status, health = invoke("/healthz", method="GET")
                self.assertEqual((status, health["version"]), (200, "1.5"))
            finally:
                finish.set(); thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(scanning.call_count, 1)
        self.assertEqual(outputs[0]["state"], "COMPLETE")

    def test_pool_failure_keeps_admission_until_other_real_worker_finishes(self):
        entered, finish = threading.Event(), threading.Event()
        inventory = (("One", "HTML", "", "https://first.example.test/jobs"),
                     ("Two", "HTML", "", "https://second.example.test/jobs"))
        output = []
        def scan(source, expected):
            if source[0] == "One":
                self.assertTrue(entered.wait(1))
                raise RuntimeError("Synthetic first future failed")
            entered.set()
            self.assertTrue(finish.wait(2))
            return "OK", []
        with patch.object(server, "SOURCE_INVENTORY", inventory), patch.object(server, "safe_scan", side_effect=scan):
            thread = threading.Thread(target=lambda: output.append(server.collect_attempt(identifier(), 2)))
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(thread.is_alive())
                with self.assertRaises(server.OperationBusy):
                    server.collect(1)
                self.assertTrue(server.OPERATION_ADMISSION.locked())
            finally:
                finish.set(); thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual((output[0]["state"], output[0]["error_code"]), ("FAILED", "RUNTIMEERROR"))

    def test_both_probe_workers_hold_admission_until_actual_completion(self):
        for kind in ["agent", "model"]:
            with self.subTest(kind=kind):
                entered, finish = threading.Event(), threading.Event()
                threads = []
                real_thread = threading.Thread
                def thread_factory(*args, **kwargs):
                    created = real_thread(*args, **kwargs)
                    threads.append(created)
                    return created
                def work():
                    entered.set()
                    self.assertTrue(finish.wait(2))
                target = "run_model_probe_background" if kind == "model" else "run_agent_probe_background"
                with patch.object(server, target, side_effect=work), patch.object(server, "ollama_ready", return_value=True), \
                        patch.object(server.threading, "Thread", side_effect=thread_factory):
                    self.assertEqual(server.start_probe(kind)[0], 202)
                    try:
                        self.assertTrue(entered.wait(1))
                        self.assertEqual(server.start_probe(kind)[0], 202)
                        self.assertEqual(server.start_probe("agent" if kind == "model" else "model")[0], 429)
                        with self.assertRaises(server.OperationBusy):
                            server.collect(1)
                        with self.assertRaises(server.OperationBusy):
                            server.collect_attempt(identifier(), 1)
                        self.assertEqual(invoke("/v1/collection-results/" + identifier(), method="GET")[0], 200)
                    finally:
                        finish.set()
                        for thread in threads:
                            thread.join(2)
                    self.assertTrue(all(not thread.is_alive() for thread in threads))
                self.assertFalse(server.MODEL_PROBE_ACTIVE)
                self.assertFalse(server.AGENT_PROBE_ACTIVE)
                self.assertFalse(server.OPERATION_ADMISSION.locked())
                with sqlite3.connect(server.DB_PATH) as conn:
                    conn.execute("DELETE FROM meta")

    def test_probe_worker_exception_still_releases_admission_and_active_flag(self):
        for kind in ["agent", "model"]:
            with self.subTest(kind=kind):
                server.acquire_operation()
                setattr(server, "MODEL_PROBE_ACTIVE" if kind == "model" else "AGENT_PROBE_ACTIVE", True)
                with patch.object(server, "run_model_probe_background" if kind == "model" else "run_agent_probe_background", side_effect=RuntimeError("Synthetic probe failure")):
                    with self.assertRaises(RuntimeError):
                        server._run_admitted_probe(kind)
                self.assertFalse(server.MODEL_PROBE_ACTIVE)
                self.assertFalse(server.AGENT_PROBE_ACTIVE)
                self.assertFalse(server.OPERATION_ADMISSION.locked())

    def test_cached_probe_status_releases_admission_without_starting_worker(self):
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("INSERT INTO meta(key,value) VALUES('agent_reach_checked',?)", (str(time.time()),))
        with patch.object(server, "get_adapter_status", return_value={"ok": True, "cached": True}), patch.object(server.threading, "Thread") as thread:
            self.assertEqual(server.start_probe("agent"), (200, {"ok": True, "cached": True}))
            thread.assert_not_called()
        self.assertFalse(server.OPERATION_ADMISSION.locked())

    def test_probe_thread_start_failure_records_failure_and_releases_admission(self):
        thread = Mock(ident=None)
        thread.start.side_effect = RuntimeError("Synthetic unavailable thread")
        with patch.object(server.threading, "Thread", return_value=thread):
            with self.assertRaises(RuntimeError):
                server.start_probe("agent")
        with sqlite3.connect(server.DB_PATH) as conn:
            record = json.loads(conn.execute("SELECT value FROM meta WHERE key='agent_reach_result'").fetchone()[0])
        self.assertEqual((record["status"], record["code"]), ("FAILED", "PROBE_START_FAILED"))
        self.assertFalse(server.AGENT_PROBE_ACTIVE)
        self.assertFalse(server.OPERATION_ADMISSION.locked())

    def test_active_probe_flag_alone_cannot_be_ignored_by_collection(self):
        for flag in ["AGENT_PROBE_ACTIVE", "MODEL_PROBE_ACTIVE"]:
            with patch.object(server, flag, True), patch.object(server, "_collect_admitted") as collect:
                with self.assertRaises(server.OperationBusy):
                    server.collect(1)
                collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
