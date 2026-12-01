"""Offline parser repair regressions. No network, credentials, sends or model calls."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import bridge_adapters as adapters
import server

FEED = next(feed for feed in adapters.APPROVED_FEEDS if feed[1] == "GREENHOUSE")


def posting(index, title="Graduate Software Engineer", description="Full-time September 2027 graduate intake."):
    return {"id": index, "internal_job_id": index + 10000, "title": title,
            "location": {"name": "London, United Kingdom"}, "content": description,
            "absolute_url": f"https://job-boards.greenhouse.io/{FEED[2]}/jobs/{index}"}


class FullFeedParserTests(unittest.TestCase):
    def test_thirteenth_relevant_row_remains_available(self):
        jobs = adapters.parse_feed({"jobs": [posting(index) for index in range(1, 14)]}, *FEED)
        self.assertEqual(len(jobs), 13)
        self.assertTrue(jobs[-1]["url"].endswith("/13"))

    def test_relevant_row_501_after_irrelevant_prefix_remains_available(self):
        rows = [posting(index, "Senior Software Engineer") for index in range(1, 501)] + [posting(501)]
        jobs = adapters.parse_feed({"jobs": rows}, *FEED)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0]["url"].endswith("/501"))

    def test_late_cohort_evidence_is_not_cut_before_filtering(self):
        desc = "Responsibilities and company background. " * 500 + "Graduate intake starts September 2027."
        self.assertGreater(len(desc), 16000)
        jobs = adapters.parse_feed({"jobs": [posting(1, description=desc)]}, *FEED)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(server.eligible_hint(jobs[0]))

    def test_greenhouse_prospects_and_malformed_identities_are_not_jobs(self):
        prospect = posting(1); prospect["internal_job_id"] = None
        malformed = posting(2); malformed["title"] = {"unexpected": "object"}
        jobs = adapters.parse_feed({"jobs": [None, {}, prospect, malformed, posting(3)]}, *FEED)
        self.assertEqual([job["url"].rsplit("/", 1)[-1] for job in jobs], ["3"])

    def test_supported_worker_families_and_unrelated_research_are_precise(self):
        desc = "Graduate intake September 2027. Research and build machine learning and neural networks."
        for title in ["Graduate Quantitative Researcher", "Graduate Deep Learning Researcher", "Graduate Research Engineer",
                      "Graduate Analytics Engineer", "Forward Deployed Engineer (New Grad)", "Graduate LLM Engineer",
                      "Graduate Artificial Intelligence Engineer", "Graduate Quant Developer"]:
            self.assertTrue(adapters.eligible_hint(title, "London, United Kingdom", desc), title)
        for title in ["Graduate Clinical Researcher", "Graduate Market Research Scientist", "Graduate User Research Engineer",
                      "Graduate Mechanical Engineer", "Graduate Quantitative Trader", "Account Executive, Platforms",
                      "Senior Quantitative Researcher", "Principal LLM Engineer"]:
            self.assertFalse(adapters.eligible_hint(title, "London, United Kingdom", desc), title)
        self.assertFalse(adapters.eligible_hint("Graduate LLM Engineer", "New York, United States", desc))
        self.assertFalse(adapters.eligible_hint("LLM Engineer Internship 2027", "Toronto, Canada", desc))
        self.assertTrue(adapters.eligible_hint("Next.js Developer Intern", "Remote, India", "Current students welcome; internship"))
        self.assertFalse(adapters.eligible_hint("Next.js Marketing Intern", "Remote, India", "Current students welcome; internship"))


class ExactRequestTests(unittest.TestCase):
    def test_content_query_is_requested_and_checked_while_source_identity_stays_canonical(self):
        expected = FEED[3] + "?content=true"
        with patch.object(server, "robots_check") as robots, patch.object(server, "_get_public", return_value=(json.dumps({"jobs": [posting(1)]}).encode(), "application/json")) as fetch:
            result = adapters.source_candidates(FEED, server.get_json, None, None, None)
        robots.assert_called_once_with(expected)
        fetch.assert_called_once_with(expected, "application/json")
        self.assertEqual(result[0]["source_url"], FEED[3])
        for other in adapters.APPROVED_FEEDS:
            self.assertEqual(adapters.feed_request_url(other[3]), other[3] + "?content=true" if other[1] == "GREENHOUSE" else other[3])

    def test_request_input_cannot_introduce_an_unreviewed_query(self):
        for value in [FEED[3] + "?content=true", FEED[3] + "?other=true", FEED[3] + "/1", "https://example.com/jobs"]:
            with self.assertRaisesRegex(ValueError, "UNREVIEWED_FEED"):
                server.get_json(value)

    def test_absent_robots_exception_is_exact_and_denials_still_fail_closed(self):
        actual = FEED[3] + "?content=true"
        with patch.object(server, "_get_public", side_effect=HTTPError(actual, 404, "missing", None, None)):
            server.robots_check(actual)
            with self.assertRaisesRegex(PermissionError, "ROBOTS_HTTP_404"):
                server.robots_check(FEED[3] + "?content=false")
        for code in [401, 403, 429, 500, 503]:
            with patch.object(server, "_get_public", side_effect=HTTPError(actual, code, "denied", None, None)):
                with self.assertRaisesRegex(PermissionError, "ROBOTS_HTTP_" + str(code)):
                    server.robots_check(actual)

    def test_effective_query_robots_disallow_never_fetches_the_feed(self):
        actual = FEED[3] + "?content=true"
        body = ("User-agent: *\nDisallow: " + actual.split(".io", 1)[1] + "\n").encode()
        with patch.object(server, "_get_public", return_value=(body, "text/plain")) as fetch:
            with self.assertRaisesRegex(PermissionError, "ROBOTS_DISALLOWED"):
                server.get_json(FEED[3])
        self.assertEqual(fetch.call_count, 1)
        self.assertTrue(fetch.call_args.args[0].endswith("/robots.txt"))

    def test_transport_still_rejects_body_over_900kb_without_truncating(self):
        url = FEED[3] + "?content=true"
        response = SimpleNamespace(status=200, geturl=lambda: url, read=lambda size: b"x" * size,
                                   headers={"Content-Type": "application/json"}, close=lambda: None)
        with patch.object(server.OPENER, "open", return_value=response):
            with self.assertRaisesRegex(ValueError, "RESPONSE_LIMIT"):
                server._get_public(url, "application/json")
        self.assertEqual(server.LIMIT_BYTES, 900000)


class CollectorOutputContractTests(unittest.TestCase):
    def test_thirteenth_role_eventually_returns_without_increasing_output_or_source_fetches(self):
        payload = {"jobs": [posting(index) for index in range(1, 14)]}
        with tempfile.TemporaryDirectory() as folder, patch.object(server, "DB_PATH", Path(folder) / "test.sqlite"), \
                patch.object(server, "SOURCE_INVENTORY", (FEED,)), patch.object(server, "get_json", return_value=payload) as fetch:
            server.init_db()
            returned = set()
            for _ in range(5):
                result = server.collect(1)
                self.assertLessEqual(len(result["items"]), 3)
                self.assertEqual(len(result["scans"]), 1)
                self.assertTrue(all(item["status"] == "HOLD" for item in result["items"]))
                returned.update(item["url"] for item in result["items"])
            self.assertEqual(fetch.call_count, 5)
            self.assertEqual(len(returned), 13)
            with sqlite3.connect(server.DB_PATH) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 13)

    def test_contracts_and_existing_review_holds_are_unchanged(self):
        self.assertEqual(server.PUBLIC_TIMEOUT, 3.0)
        self.assertEqual(server.REVIEW_REQUIRED_HOSTS, frozenset({"api.ashbyhq.com", "api.lever.co"}))
        for invalid in [0, 3, True, 2.0]:
            with self.assertRaises(ValueError):
                server.collect(invalid)


if __name__ == "__main__":
    unittest.main()
