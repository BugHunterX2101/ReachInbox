"""Offline recovery/admission integration tests against actual handlers and SQLite."""
import contextlib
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
from pathlib import Path
from unittest.mock import Mock, patch

import server


TOKEN = "offline-test-token-" + "x" * 40
EMPTY = {"ok": True, "items": [], "scans": [], "state": {"sources": 2, "cursor": 0}}


def identifier():
    return str(uuid.uuid4())


def handler(path, payload=None, token=TOKEN, writer=None):
    item = server.Handler.__new__(server.Handler)
    raw = json.dumps(payload).encode() if payload is not None else b""
    item.path = path
    item.headers = {"Content-Length": str(len(raw)), "X-CareerOps-Token": token}
    item.rfile = io.BytesIO(raw)
    item.wfile = writer or io.BytesIO()
    item.send_response = Mock()
    item.send_header = Mock()
    item.end_headers = Mock()
    return item


def invoke(path, payload=None, token=TOKEN, method="POST"):
    item = handler(path, payload, token)
    (item.do_GET if method == "GET" else item.do_POST)()
    return item.send_response.call_args.args[0], json.loads(item.wfile.getvalue())


class RecoveryFixture(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.patches = [patch.object(server, "DB_PATH", Path(self.folder.name) / "bridge.sqlite"),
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
        with sqlite3.connect(server.DB_PATH) as conn:
            return conn.execute("SELECT * FROM collection_attempts ORDER BY attempt_id").fetchall()


class RecoveryTests(RecoveryFixture):
    def test_source_error_logs_keep_safe_failure_code_without_response_text(self):
        source = ("Synthetic", "HTML", "", "https://example.test/jobs")
        for message, expected in [("RESPONSE_LIMIT", "RESPONSE_LIMIT"),
                                  ("FEED_SCHEMA_INVALID", "FEED_SCHEMA_INVALID"),
                                  ("Private remote response body", "ValueError")]:
            log = io.StringIO()
            with patch.object(server, "scan_source", side_effect=ValueError(message)), contextlib.redirect_stdout(log):
                result = server.safe_scan(source)
            record = json.loads(log.getvalue())
            self.assertEqual(result, ("ERROR", []))
            self.assertEqual((record["event"], record["code"], record["error_type"]), ("source_scan_error", expected, "ValueError"))
            self.assertNotIn("Private remote response body", log.getvalue())

    def test_legacy_response_stays_unchanged_and_creates_no_outbox_attempt(self):
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            status, result = invoke("/v1/collect", {"max_sources": 1})
        self.assertEqual((status, result), (200, EMPTY))
        collect.assert_called_once_with(1, [], [])
        self.assertEqual(self.records(), [])

    def test_completed_result_is_saved_before_http_write_and_replayed_byte_exactly(self):
        attempt = identifier()
        request = {"attempt_id": attempt, "max_sources": 2, "skip_sources": ["https://example.test/é"], "resume_after_sources": []}
        written = []
        class LostResponse:
            def write(inner, raw):
                rows = self.records()
                self.assertEqual(rows[0][2], "COMPLETE")
                self.assertEqual(rows[0][5].encode("utf-8"), raw)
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
        result = json.loads(written[0])
        canonical = '{"max_sources":2,"resume_after_sources":[],"skip_sources":["https://example.test/é"]}'
        self.assertEqual(result["request_sha256"], hashlib.sha256(canonical.encode("utf-8")).hexdigest())
        self.assertEqual(result["state"], "COMPLETE")
        self.assertEqual(result["result"], EMPTY)
        self.assertLessEqual(len(written[0]), 65536)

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
        self.assertEqual(first["state"], "FAILED")
        self.assertEqual(first["error_code"], "RUNTIMEERROR")
        self.assertIsNone(first["result"])
        self.assertEqual(collect.call_count, 1)

    def test_lost_checkpoint_commit_ack_reads_saved_completion_before_failure(self):
        attempt = identifier()
        original = server._save_attempt_result
        def lost_ack(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("Synthetic lost commit acknowledgement")
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect, patch.object(server, "_save_attempt_result", side_effect=lost_ack) as save:
            result = server.collect_attempt(attempt, 1)
        self.assertEqual(result["state"], "COMPLETE")
        self.assertEqual(server.collection_result(attempt), result)
        self.assertEqual((collect.call_count, save.call_count), (1, 1))

    def test_unwritable_final_checkpoint_leaves_started_tombstone_without_rescan(self):
        attempt = identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect, patch.object(server, "_save_attempt_result", side_effect=OSError("Synthetic disk failure")):
            with self.assertRaises(OSError):
                server.collect_attempt(attempt, 1)
            self.assertEqual(server.collect_attempt(attempt, 1)["state"], "STARTED")
            self.assertEqual(collect.call_count, 1)
        self.assertEqual(server.collection_result(attempt)["state"], "STARTED")

    def test_oversized_result_fails_explicitly_instead_of_returning_a_prefix(self):
        with patch.object(server, "_collect_admitted", return_value={**EMPTY, "oversize": "x" * 65536}):
            result = server.collect_attempt(identifier(), 1)
        self.assertEqual((result["state"], result["error_code"]), ("FAILED", "COLLECTION_RESULT_LIMIT"))
        self.assertIsNone(result["result"])
        self.assertLess(len(server.bounded_result_json(result)), 65536)

    def test_expired_get_is_read_only_and_keeps_hash_tombstone(self):
        attempt = identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            original = server.collect_attempt(attempt, 1)
            with sqlite3.connect(server.DB_PATH) as conn:
                conn.execute("UPDATE collection_attempts SET completed_epoch=? WHERE attempt_id=?", (time.time() - server.COLLECTION_RESULT_SECONDS - 1, attempt))
            before = self.records()
            status, result = invoke("/v1/collection-results/" + attempt, method="GET")
            self.assertEqual((status, result["state"], result["error_code"]), (200, "UNAVAILABLE", "RESULT_UNAVAILABLE"))
            self.assertIsNone(result["request_sha256"])
            self.assertEqual(self.records(), before)
            self.assertEqual(server.collect_attempt(attempt, 1), result)
            with self.assertRaises(server.AttemptConflict):
                server.collect_attempt(attempt, 2)
            self.assertEqual(collect.call_count, 1)
            self.assertNotEqual(original["completed_utc"], None)

    def test_capacity_fails_closed_without_evicting_any_attempt(self):
        attempt = identifier()
        with patch.object(server, "COLLECTION_ATTEMPT_LIMIT", 1), patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            old = server.collect_attempt(attempt, 1)
            before = self.records()
            status, data = invoke("/v1/collect", {"attempt_id": identifier(), "max_sources": 1})
            self.assertEqual((status, data["error"]), (429, "ATTEMPT_CAPACITY_REACHED"))
            self.assertEqual(self.records(), before)
            self.assertEqual(server.collect_attempt(attempt, 1), old)
            self.assertEqual(collect.call_count, 1)

    def test_restart_marks_started_failed_and_keeps_completed_result_immutable(self):
        first, second = identifier(), identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            completed = server.collect_attempt(first, 1)
            params = server.collection_parameters(1)
            hashed = hashlib.sha256(server.canonical_json(params).encode()).hexdigest()
            with sqlite3.connect(server.DB_PATH) as conn:
                conn.execute("INSERT INTO collection_attempts(attempt_id,request_sha256,state,created_epoch) VALUES(?,?,'STARTED',?)", (second, hashed, time.time()))
            server.init_db()
            failed = server.collect_attempt(second, 1)
            self.assertEqual((failed["state"], failed["error_code"]), ("FAILED", "PROCESS_RESTARTED"))
            self.assertEqual(server.collection_result(first), completed)
            self.assertEqual(collect.call_count, 1)

    def test_unknown_or_missing_after_cache_loss_get_does_not_write_or_scan(self):
        before = self.records()
        with patch.object(server, "_collect_admitted", side_effect=AssertionError("GET may not collect")):
            status, data = invoke("/v1/collection-results/" + identifier(), method="GET")
        self.assertEqual((status, data["state"]), (200, "UNAVAILABLE"))
        self.assertEqual(self.records(), before)

    def test_missing_database_get_returns_unavailable_without_creating_a_file(self):
        server.DB_PATH.unlink()
        with patch.object(server, "_collect_admitted", side_effect=AssertionError("GET may not collect")):
            status, data = invoke("/v1/collection-results/" + identifier(), method="GET")
        self.assertEqual((status, data["state"]), (200, "UNAVAILABLE"))
        self.assertFalse(server.DB_PATH.exists())

    def test_get_uses_read_only_sqlite_and_does_not_recreate_missing_schema(self):
        with sqlite3.connect(server.DB_PATH) as conn:
            conn.execute("DROP TABLE collection_attempts")
        before = server.DB_PATH.read_bytes()
        status, data = invoke("/v1/collection-results/" + identifier(), method="GET")
        self.assertEqual((status, data["state"]), (200, "UNAVAILABLE"))
        self.assertEqual(server.DB_PATH.read_bytes(), before)
        with server.attempt_database(readonly=True) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE forbidden (value TEXT)")

    def test_result_get_requires_auth_and_rejects_noncanonical_ids(self):
        with patch.object(server, "collection_result") as read:
            for token in ["", "wrong-token"]:
                self.assertEqual(invoke("/v1/collection-results/" + identifier(), token=token, method="GET")[0], 403)
            read.assert_not_called()
        for invalid in ["bad", identifier() + "?other=true", identifier().upper(), "../collect", uuid.uuid4().hex,
                        "00000000-0000-0000-0000-000000000000", "12345678-1234-0123-8123-123456789abc",
                        "12345678-1234-4123-7123-123456789abc"]:
            with patch.object(server, "attempt_database", side_effect=AssertionError("Invalid UUID may not open SQLite")):
                self.assertEqual(invoke("/v1/collection-results/" + invalid, method="GET")[0], 400)
                self.assertEqual(invoke("/v1/collect", {"attempt_id": invalid})[0], 400)

    def test_invalid_requests_have_no_attempt_record_or_discovery(self):
        with patch.object(server, "_collect_admitted") as collect:
            for data in [{"attempt_id": "bad"}, {"attempt_id": identifier(), "max_sources": 3},
                         {"attempt_id": identifier(), "skip_sources": ["x"] * 33},
                         {"attempt_id": identifier(), "resume_after_sources": ["x"] * 3},
                         {"attempt_id": identifier(), "new_target": "https://example.test"}]:
                self.assertEqual(invoke("/v1/collect", data)[0], 400)
            collect.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_corrupted_saved_record_is_failed_without_reexecution(self):
        attempt = identifier()
        with patch.object(server, "_collect_admitted", return_value=EMPTY) as collect:
            server.collect_attempt(attempt, 1)
            with sqlite3.connect(server.DB_PATH) as conn:
                conn.execute("UPDATE collection_attempts SET response_json='not-json' WHERE attempt_id=?", (attempt,))
            result = server.collect_attempt(attempt, 1)
        self.assertEqual((result["state"], result["error_code"]), ("FAILED", "RESULT_RECORD_INVALID"))
        self.assertEqual(collect.call_count, 1)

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
                for path, data in [("/v1/collect", {"max_sources": 1}),
                                   ("/v1/collect", {"attempt_id": identifier(), "max_sources": 1}),
                                   ("/v1/agent-probe", {}), ("/v1/model-probe", {})]:
                    started = time.monotonic()
                    self.assertEqual(invoke(path, data)[0], 429)
                    self.assertLess(time.monotonic() - started, 0.25)
                self.assertEqual(len(self.records()), 1)
                with patch.object(server, "installed", return_value=True), patch.object(server.shutil, "which", return_value="synthetic"):
                    status, health = invoke("/healthz", method="GET")
                self.assertEqual((status, health["version"]), (200, "1.4"))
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
