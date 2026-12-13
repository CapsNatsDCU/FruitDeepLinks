import json
import io
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from xtream_ingest import (  # noqa: E402
    XtreamClient,
    XtreamConfig,
    XtreamError,
    build_stream_url,
    ensure_schema,
    fetch_snapshot,
    ingest_payload,
    load_config,
    load_metadata_configs,
    normalize_stream,
    parse_category_ids,
    parse_stop_from_name,
    parse_start_from_name,
    redact_credentials,
    run,
    stable_event_id,
)
from event_naming import programming_name  # noqa: E402


def config(**overrides):
    values = {
        "enabled": True,
        "server_url": "http://provider.example:8080",
        "username": "user name",
        "password": "p@ss/word",
        "category_ids": ("10", "20"),
        "timezone_name": "America/New_York",
        "default_duration_minutes": 120,
    }
    values.update(overrides)
    return XtreamConfig(**values)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("request URL would normally appear here")

    def json(self):
        return self.payload

    def close(self):
        pass


class FakeSession:
    def __init__(self, payload):
        self.headers = {}
        self.payload = payload
        self.calls = []

    def get(self, url, params, timeout):
        self.calls.append((url, params, timeout))
        return FakeResponse(self.payload)


class FakeCompleted:
    def __init__(self, returncode=0, stdout="[]", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    def __init__(self, completed=None, error=None):
        self.completed = completed or FakeCompleted()
        self.error = error
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.error:
            raise self.error
        return self.completed


class XtreamParsingTest(unittest.TestCase):
    def test_catalog_retries_alternate_host_with_same_account(self):
        cfg = config(fallback_server_url="http://alternate.example")
        primary = FakeSession([])
        primary.get = lambda *args, **kwargs: FakeResponse([], status_code=403)
        alternate = Mock()
        alternate.get.return_value = FakeResponse([{"category_id": "10", "category_name": "Sports"}])
        runner = FakeRunner(FakeCompleted(returncode=22))
        client = XtreamClient(cfg, session=primary, subprocess_runner=runner)
        with patch("xtream_ingest.requests.Session", return_value=alternate):
            rows = client.get_live_categories()
        self.assertEqual("10", rows[0]["category_id"])
        self.assertEqual("http://alternate.example/player_api.php", alternate.get.call_args.args[0])
        self.assertEqual(1, len(runner.calls))
        self.assertEqual(cfg.username, alternate.get.call_args.kwargs["params"]["username"])

    def test_metadata_requests_try_next_account_and_keep_working_account_first(self):
        first = config(username="first-user", password="first-secret")
        second = config(username="second-user", password="second-secret")
        primary = Mock()
        primary.get.return_value = FakeResponse([], status_code=403)
        runner = FakeRunner(FakeCompleted(returncode=22, stderr="first-secret"))
        payloads = {
            "get_live_categories": [{"category_id": "10", "category_name": "Sports"}],
            "get_live_streams": [{"stream_id": "55", "name": "Sports feed"}],
            "get_short_epg": {"epg_listings": [{"title": "Game", "start_timestamp": "1788375600"}]},
        }
        fallback_sessions = []

        def fallback_session():
            session = Mock()
            session.get.side_effect = lambda url, params, timeout: FakeResponse(payloads[params["action"]])
            fallback_sessions.append(session)
            return session

        client = XtreamClient(first, session=primary, subprocess_runner=runner)
        client.metadata_configs = (first, second)
        with patch("xtream_ingest.requests.Session", side_effect=fallback_session):
            self.assertEqual("10", client.get_live_categories()[0]["category_id"])
            self.assertEqual("55", client.get_live_streams("10")[0]["stream_id"])
            self.assertEqual("Game", client.get_short_epg("55")[0]["title"])
        primary.get.assert_called_once()
        self.assertEqual(1, len(runner.calls))
        self.assertEqual(3, len(fallback_sessions))
        self.assertTrue(all(session.close.call_count == 1 for session in fallback_sessions))
        self.assertEqual(second, client.metadata_configs[0])

    def test_metadata_failure_after_all_accounts_has_no_credentials(self):
        first = config(username="first-user", password="first-secret")
        second = config(username="second-user", password="second-secret")
        primary = Mock()
        primary.get.return_value = FakeResponse([], status_code=403)
        fallback = Mock()
        fallback.get.return_value = FakeResponse([], status_code=403)
        client = XtreamClient(first, session=primary,
                              subprocess_runner=FakeRunner(FakeCompleted(returncode=22)))
        client.metadata_configs = (first, second)
        with patch("xtream_ingest.requests.Session", return_value=fallback), self.assertRaises(XtreamError) as caught:
            client.get_live_categories()
        self.assertIn("all enabled accounts", str(caught.exception))
        self.assertIn("Python HTTP: HTTP 403 (2)", str(caught.exception))
        self.assertIn("curl transport failed for action get_live_categories with exit code 22 (2)",
                      str(caught.exception))
        for secret in ("first-user", "first-secret", "second-user", "second-secret"):
            self.assertNotIn(secret, str(caught.exception))

    def test_request_timeout_reports_class_without_authenticated_url(self):
        session = Mock()
        session.get.side_effect = requests.exceptions.Timeout(
            "http://provider.example/player_api.php?username=user%20name&password=p%40ss%2Fword"
        )
        client = XtreamClient(config(), session=session,
                              subprocess_runner=FakeRunner(FakeCompleted(returncode=28)))
        with self.assertRaises(XtreamError) as caught:
            client.get_live_streams("10")
        message = str(caught.exception)
        self.assertIn("Python HTTP: timeout", message)
        self.assertIn("timed out during get_live_streams", message)
        for secret in ("user name", "p@ss/word", "user%20name", "p%40ss%2Fword"):
            self.assertNotIn(secret, message)

    def test_api_response_parsing_and_request_shape(self):
        session = FakeSession([{"category_id": "10", "category_name": "Sports"}, "bad"])
        runner = FakeRunner(error=AssertionError("curl must not run on requests success"))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        result = client.get_live_categories()
        self.assertEqual(result, [{"category_id": "10", "category_name": "Sports"}])
        _, params, _ = session.calls[0]
        self.assertEqual(params["action"], "get_live_categories")
        self.assertEqual(params["username"], "user name")
        self.assertEqual(params["password"], "p@ss/word")
        self.assertEqual(runner.calls, [])

    def test_full_live_stream_request_omits_category_filter(self):
        session = FakeSession([{"stream_id": 55, "category_id": "10", "name": "Sports feed"}])
        client = XtreamClient(config(), session=session,
                              subprocess_runner=FakeRunner(error=AssertionError("curl must not run")))
        rows = client.get_all_live_streams()
        self.assertEqual("10", rows[0]["category_id"])
        _, params, timeout = session.calls[0]
        self.assertEqual("get_live_streams", params["action"])
        self.assertNotIn("category_id", params)
        self.assertEqual(client.timeout, timeout)

    def test_requests_failure_falls_back_to_curl(self):
        session = FakeSession([])
        session.get = lambda *args, **kwargs: FakeResponse([], status_code=503)
        runner = FakeRunner(FakeCompleted(stdout=json.dumps([
            {"stream_id": 55, "name": "NHL | 8/29 7pm Teams"}
        ])))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        rows = client.get_live_streams("10")
        self.assertEqual(rows[0]["stream_id"], 55)
        command, kwargs = runner.calls[0]
        self.assertEqual(command[:4], ["curl", "-sS", "-L", "--max-time"])
        self.assertNotIn("-4", command)
        self.assertIn("category_id=10", command)
        self.assertNotIn("shell", kwargs)
        self.assertNotIn("user name", repr(command))
        self.assertNotIn("p@ss/word", repr(command))
        self.assertIn('data-urlencode = "username=user name"', kwargs["input"])

    def test_unusable_requests_response_falls_back_to_curl(self):
        session = FakeSession({"user_info": {"auth": 1}})
        runner = FakeRunner(FakeCompleted(stdout='[{"category_id":"10"}]'))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        self.assertEqual(client.get_live_categories(), [{"category_id": "10"}])
        self.assertEqual(len(runner.calls), 1)

    def test_empty_requests_response_is_confirmed_by_curl(self):
        session = FakeSession([])
        runner = FakeRunner(FakeCompleted(stdout='[{"category_id":"10"}]'))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        self.assertEqual(client.get_live_categories(), [{"category_id": "10"}])
        self.assertEqual(len(runner.calls), 1)

    def test_category_curl_has_its_own_timeout(self):
        session = FakeSession([])
        runner = FakeRunner(FakeCompleted(stdout='[{"category_id":"10"}]'))
        client = XtreamClient(config(), session=session, subprocess_runner=runner,
                               timeout=20, catalog_timeout=90)
        self.assertEqual(client.get_live_categories(), [{"category_id": "10"}])
        command, kwargs = runner.calls[0]
        self.assertEqual(command[command.index("--max-time") + 1], "90")
        self.assertEqual(kwargs["timeout"], 95)
        self.assertEqual(session.calls[0][2], 20)

    def test_short_epg_accepts_enveloped_rows_and_stream_id(self):
        session = FakeSession({
            "epg_listings": [{
                "id": "epg-555",
                "title": "Capitals @ Lightning",
                "description": "NHL live coverage",
                "start_timestamp": "1788375600",
                "stop_timestamp": "1788382800",
            }]
        })
        runner = FakeRunner(error=AssertionError("curl must not run on requests success"))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        rows = client.get_short_epg("555")
        self.assertEqual(rows[0]["title"], "Capitals @ Lightning")
        _, params, _ = session.calls[0]
        self.assertEqual(params["action"], "get_short_epg")
        self.assertEqual(params["stream_id"], "555")
        self.assertNotIn("category_id", params)

    def test_snapshot_enriches_each_stream_when_epg_is_available(self):
        class Client:
            def __init__(self):
                self.epg_calls = []

            def get_live_categories(self):
                return [{"category_id": "10", "category_name": "NHL"}]

            def get_live_streams(self, category_id):
                return [
                    {"stream_id": "555", "name": "Match channel 1"},
                    {"stream_id": "556", "name": "Match channel 2"},
                ]

            def get_short_epg(self, stream_id):
                self.epg_calls.append(stream_id)
                return [{"title": f"Team {stream_id} @ Home", "start_timestamp": "1788375600"}]

        client = Client()
        progress = []
        _, streams = fetch_snapshot(
            client, config(category_ids=("10",)),
            progress_reporter=lambda event, **fields: progress.append((event, fields)),
        )
        self.assertEqual(client.epg_calls, ["555", "556"])
        self.assertEqual(streams["10"][0]["epg_title"], "Team 555 @ Home")
        self.assertEqual(streams["10"][1]["epg_title"], "Team 556 @ Home")
        self.assertEqual("ready", progress[-1][1]["status"])

    def test_invalid_curl_json_is_safe(self):
        session = FakeSession({"not": "a list"})
        runner = FakeRunner(FakeCompleted(stdout="not-json user name p@ss/word"))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        with self.assertRaises(XtreamError) as caught:
            client.get_live_categories()
        message = str(caught.exception)
        self.assertIn("invalid JSON", message)
        self.assertNotIn("user name", message)
        self.assertNotIn("p@ss/word", message)

    def test_curl_process_error_is_safe(self):
        session = FakeSession([])
        runner = FakeRunner(error=RuntimeError(
            "curl failed for username=user name password=p@ss/word"
        ))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        with self.assertRaises(XtreamError) as caught:
            client.get_live_categories()
        message = str(caught.exception)
        self.assertIn("could not run", message)
        self.assertNotIn("user name", message)
        self.assertNotIn("p@ss/word", message)

    def test_curl_failure_is_safe(self):
        session = FakeSession([])
        session.get = lambda *args, **kwargs: FakeResponse([], status_code=500)
        runner = FakeRunner(FakeCompleted(
            returncode=28,
            stderr="failed http://provider/player_api.php?username=user%20name&password=p%40ss%2Fword",
        ))
        client = XtreamClient(config(), session=session, subprocess_runner=runner)
        with self.assertRaises(XtreamError) as caught:
            client.get_live_streams("10")
        message = str(caught.exception)
        self.assertIn("timed out during get_live_streams after 20 seconds", message)
        for secret in ("user name", "p@ss/word", "user%20name", "p%40ss%2Fword"):
            self.assertNotIn(secret, message)

    def test_category_filtering_fetches_only_configured_ids(self):
        class Client:
            def __init__(self):
                self.calls = []

            def get_live_categories(self):
                return [
                    {"category_id": "10", "category_name": "One"},
                    {"category_id": "20", "category_name": "Two"},
                    {"category_id": "30", "category_name": "Do not fetch"},
                ]

            def get_live_streams(self, category_id):
                self.calls.append(category_id)
                return [{"stream_id": category_id}]

        client = Client()
        _, streams = fetch_snapshot(client, config())
        self.assertEqual(client.calls, ["10", "20"])
        self.assertEqual(set(streams), {"10", "20"})

    def test_category_fetches_overlap_with_independent_clients(self):
        barrier = threading.Barrier(2, timeout=2)
        workers = []

        class Worker:
            def __init__(self, initial):
                self.session = Mock()
                self.initial = initial

            def get_live_streams(self, category_id):
                if self.initial:
                    barrier.wait()
                if category_id == "20":
                    raise XtreamError("Category request failed")
                return [{"stream_id": "55", "name": "NHL game"}]

        client = XtreamClient(config())
        try:
            client.get_live_categories = lambda: [
                {"category_id": "10", "category_name": "One"},
                {"category_id": "20", "category_name": "Two"},
            ]
            client.get_short_epg = lambda _stream_id: []

            def make_worker():
                worker = Worker(initial=len(workers) < 3)
                workers.append(worker)
                return worker

            client.metadata_worker = make_worker
            diagnostics = {}
            _, streams = fetch_snapshot(client, config(), diagnostics)
        finally:
            client.session.close()

        self.assertEqual(["10"], list(streams))
        self.assertEqual(["20"], diagnostics["failed_category_ids"])
        self.assertEqual(["10"], diagnostics["fetched_category_ids"])
        self.assertEqual(4, len(workers))
        for worker in workers:
            worker.session.close.assert_called_once_with()

    def test_first_category_epg_is_ready_while_another_category_is_fetching(self):
        first_ready = threading.Event()
        stages = []

        class Worker:
            def __init__(self):
                self.session = Mock()

            def get_live_streams(self, category_id):
                if category_id == "20":
                    if not first_ready.wait(timeout=2):
                        raise AssertionError("Second category waited for the full fetch phase")
                return [{"stream_id": category_id, "name": "NHL event"}]

            def get_short_epg(self, stream_id):
                stages.append(("epg", stream_id))
                return []

        client = XtreamClient(config())
        try:
            client.get_live_categories = lambda: [
                {"category_id": "10", "category_name": "First"},
                {"category_id": "20", "category_name": "Second"},
            ]
            client.metadata_worker = Worker
            _, streams = fetch_snapshot(
                client, config(), on_category_ready=lambda category_id, _name, _rows: (
                    stages.append(("ready", category_id)),
                    first_ready.set() if category_id == "10" else None,
                ),
            )
        finally:
            client.session.close()
        self.assertEqual(["10", "20"], list(streams))
        self.assertLess(stages.index(("ready", "10")), stages.index(("epg", "20")))

    def test_transient_category_failure_retries_after_other_categories(self):
        calls = []
        lock = threading.Lock()

        class Worker:
            def __init__(self):
                self.session = Mock()

            def get_live_streams(self, category_id):
                with lock:
                    calls.append(category_id)
                    attempt = calls.count(category_id)
                if category_id == "20" and attempt == 1:
                    raise XtreamError("Provider timed out")
                return [{"stream_id": category_id, "name": "NHL game"}]

            def get_short_epg(self, _stream_id):
                return []

        selected = config(category_ids=("10", "20", "30"))
        client = XtreamClient(selected)
        try:
            client.get_live_categories = lambda: [
                {"category_id": category_id, "category_name": "Sports"}
                for category_id in selected.category_ids
            ]
            client.metadata_worker = Worker
            diagnostics = {}
            with patch("xtream_ingest.time.sleep") as pause:
                _, streams = fetch_snapshot(client, selected, diagnostics)
        finally:
            client.session.close()
        self.assertEqual(["10", "20", "30"], list(streams))
        self.assertEqual([], diagnostics["failed_category_ids"])
        self.assertEqual(2, calls.count("20"))
        self.assertLess(calls.index("30"), len(calls) - 1)
        pause.assert_called_with(5)

    def test_repeated_category_failures_log_safe_reasons_and_back_off(self):
        class Worker:
            def __init__(self):
                self.session = Mock()

            def get_live_streams(self, category_id):
                if category_id != "7":
                    raise XtreamError("provider timeout for user name")
                return [{"stream_id": "7", "name": "NHL game"}]

        client = XtreamClient(config(category_ids=tuple(str(i) for i in range(1, 8))))
        reports = []
        output = io.StringIO()
        try:
            client.get_live_categories = lambda: [
                {"category_id": str(i), "category_name": f"Category {i}"}
                for i in range(1, 8)
            ]
            client.get_short_epg = lambda _stream_id: []
            client.metadata_worker = Worker
            with patch("xtream_ingest.time.sleep") as pause, redirect_stdout(output):
                _, streams = fetch_snapshot(
                    client, client.config, progress_reporter=lambda event, **fields: reports.append((event, fields))
                )
        finally:
            client.session.close()

        self.assertEqual(["7"], list(streams))
        pause.assert_called_with(5)
        failed = [fields for event, fields in reports
                  if event == "xtream_category_update" and fields.get("status") == "failed"]
        self.assertEqual(6, len(failed))
        self.assertTrue(all("provider timeout for [REDACTED]" in item["detail"] for item in failed))
        self.assertIn("fetch backing off 5s", output.getvalue())
        self.assertNotIn("user name", output.getvalue())

    def test_metadata_worker_has_its_own_session_and_account_order(self):
        client = XtreamClient(config())
        client.session.cookies.set("session", "test-cookie")
        alternate = config(username="fallback")
        client.metadata_configs = (client.config, alternate)
        worker = client.metadata_worker()
        try:
            self.assertIsNot(client.session, worker.session)
            self.assertEqual(client.metadata_configs, worker.metadata_configs)
            self.assertEqual("test-cookie", worker.session.cookies.get("session"))
            worker.session.cookies.set("session", "worker-cookie")
            self.assertEqual("test-cookie", client.session.cookies.get("session"))
            worker._prefer_metadata_config(alternate)
            self.assertEqual(client.config, client.metadata_configs[0])
        finally:
            worker.session.close()
            client.session.close()

    def test_parallel_category_results_keep_configured_order(self):
        second_reported = threading.Event()

        class Worker:
            def __init__(self):
                self.session = Mock()

            def get_live_streams(self, category_id):
                if category_id == "10":
                    if not second_reported.wait(timeout=2):
                        raise AssertionError("Category requests did not overlap")
                return [{"stream_id": category_id}]

        client = XtreamClient(config())
        try:
            client.get_live_categories = lambda: [
                {"category_id": "10"}, {"category_id": "20"},
            ]
            client.get_short_epg = lambda _stream_id: []
            client.metadata_worker = Worker
            diagnostics = {}

            def report(_event, **fields):
                if fields.get("category_id") == "20" and fields.get("status") == "fetched":
                    second_reported.set()

            _, streams = fetch_snapshot(
                client, config(), diagnostics, progress_reporter=report,
            )
        finally:
            client.session.close()

        self.assertEqual(["10", "20"], list(streams))
        self.assertEqual(["10", "20"], diagnostics["fetched_category_ids"])

    def test_missing_configured_category_does_not_block_available_categories(self):
        calls = []

        class Client:
            def get_live_categories(self):
                return [{"category_id": "10", "category_name": "MLB PPV"}]

            def get_live_streams(self, category_id):
                calls.append(category_id)
                return [{"stream_id": 1, "name": "MLB event"}]

        diagnostics = {}

        _, streams = fetch_snapshot(
            Client(),
            config(category_ids=("10", "retired")),
            diagnostics,
        )

        self.assertEqual(calls, ["10"])
        self.assertEqual(set(streams), {"10"})
        self.assertEqual(diagnostics["missing_category_ids"], ["retired"])
        self.assertEqual(diagnostics["failed_category_ids"], [])
        self.assertEqual(diagnostics["fetched_category_ids"], ["10"])

    def test_all_configured_categories_missing_is_an_error(self):
        class Client:
            def get_live_categories(self):
                return [{"category_id": "other", "category_name": "Other"}]

        with self.assertRaisesRegex(XtreamError, "None of the configured"):
            fetch_snapshot(Client(), config(category_ids=("retired",)))

    def test_category_ids_support_comma_and_json_but_never_empty_full_import(self):
        self.assertEqual(parse_category_ids("10, 20,10"), ("10", "20"))
        self.assertEqual(parse_category_ids('["30", 40]'), ("30", "40"))
        with self.assertRaises(XtreamError):
            config(category_ids=()).validate()

    def test_normalization_is_stable_and_marks_inferred_duration(self):
        stream = {
            "stream_id": 555,
            "name": "NHL | Capitals @ Lightning | 2026-09-01 7:00 PM",
            "stream_icon": "https://img.example/555.png",
            "epg_channel_id": "nhl.555",
            "container_extension": "m3u8",
        }
        # Keep the fixture inside the parser's live-event window.  This is a
        # stable normalization test, not a wall-clock acceptance test.
        now = datetime(2026, 8, 31, 12, tzinfo=timezone.utc)
        first = normalize_stream(stream, "10", "NHL PPV", config(), now=now)
        second = normalize_stream(stream, "10", "NHL PPV", config(), now=now)
        self.assertEqual(first["event"]["id"], second["event"]["id"])
        self.assertEqual(first["event"]["id"], stable_event_id("10", 555))
        self.assertEqual(first["playable"]["provider"], "xtream")
        self.assertEqual(first["playable"]["logical_service"], "xtream")
        self.assertIsNone(first["playable"]["stream_url"])
        metadata = json.loads(first["playable"]["stream_metadata_json"])
        self.assertEqual(metadata["category_id"], "10")
        self.assertEqual(metadata["epg_channel_id"], "nhl.555")
        self.assertTrue(metadata["duration_inferred"])

    def test_epg_match_title_and_timing_drive_normalization(self):
        stream = {
            "stream_id": 557,
            "name": "Match channel 557",
            "xtream_epg": {
                "title": "NHL | Capitals @ Lightning",
                "description": "NHL live coverage",
                "channel_name": "ESPN+",
                "start_timestamp": "1788375600",
                "stop_timestamp": "1788382800",
            },
        }
        normalized = normalize_stream(
            stream,
            "10",
            "Sports",
            config(),
            now=datetime(2026, 9, 2, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(normalized["event"]["title"], "NHL | Capitals @ Lightning")
        self.assertEqual(normalized["event"]["synopsis"], "NHL live coverage")
        self.assertEqual(normalized["event"]["start_utc"], "2026-09-02T19:00:00Z")
        self.assertEqual(
            programming_name(normalized["event"]),
            "[NHL] Capitals @ Lightning (ESPN+)",
        )

    def test_embedded_stop_time_is_provider_timing(self):
        stream = {
            "stream_id": 556,
            "name": "MLB 02 | Braves x Nationals start:2026-09-02 18:05:00 stop:2026-09-03 01:18:20",
        }
        now = datetime(2026, 9, 2, 12, tzinfo=timezone.utc)
        normalized = normalize_stream(stream, "10", "MLB PPV", config(), now=now)
        self.assertEqual("2026-09-02T22:05:00Z", normalized["event"]["start_utc"])
        self.assertEqual("2026-09-03T05:18:20Z", normalized["event"]["end_utc"])
        metadata = json.loads(normalized["playable"]["stream_metadata_json"])
        self.assertFalse(metadata["duration_inferred"])
        self.assertEqual("provider", metadata["timing_source"])
        self.assertEqual(datetime(2026, 9, 3, 5, 18, 20, tzinfo=timezone.utc), parse_stop_from_name(stream["name"], "America/New_York"))

    def test_real_provider_name_without_year_or_colon(self):
        local_zone = ZoneInfo("America/New_York")
        now = datetime(2026, 8, 28, 17, 30, tzinfo=local_zone)
        parsed = parse_start_from_name(
            "NFL | 05 - 8/28 6pm Commanders at Ravens",
            "America/New_York",
            now=now,
            event_window_days=7,
        )
        self.assertEqual(parsed, datetime(2026, 8, 28, 22, 0, tzinfo=timezone.utc))

    def test_generic_nfl_slot_uses_parseable_short_epg_title(self):
        """A provider can name the slot generically while EPG carries the fixture."""
        now = datetime(2026, 8, 28, 17, 30, tzinfo=ZoneInfo("America/New_York"))
        normalized = normalize_stream(
            {
                "stream_id": "nfl-500",
                "name": "NFL PPV 05",
                "xtream_epg": {
                    "title": "NFL | 05 - 8/28 6pm Commanders at Ravens",
                    "description": "NFL live coverage",
                },
            },
            "10",
            "NFL PPV",
            config(event_window_days=7),
            now=now,
        )
        self.assertIsNotNone(normalized)
        self.assertEqual(
            "NFL | 05 - 8/28 6pm Commanders at Ravens",
            normalized["event"]["title"],
        )
        self.assertEqual("2026-08-28T22:00:00Z", normalized["event"]["start_utc"])

    def test_supported_yearless_provider_formats(self):
        now = datetime(2026, 8, 29, 12, 0, tzinfo=ZoneInfo("America/New_York"))
        cases = {
            "NHL | 8/29 7pm Capitals at Rangers": (2026, 8, 29, 23, 0),
            "NHL | 08/29 7:00 PM Capitals at Rangers": (2026, 8, 29, 23, 0),
            "ESPN+ | 8/30 3pm Team A vs Team B": (2026, 8, 30, 19, 0),
            "ESPN+ | 8/30 15:30 Team A vs Team B": (2026, 8, 30, 19, 30),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(
                    parse_start_from_name(
                        name, "America/New_York", now=now, event_window_days=7
                    ),
                    datetime(*expected, tzinfo=timezone.utc),
                )

    def test_iso_pipe_clock_honors_gmt_and_structured_epg_precedence(self):
        title = ("Next | Surrey 89ers v Leicester Riders | Super League Basketball | "
                 "2026-12-11 | 19:30 (GMT) | 8K EXCLUSIVE | US: DAZN PPV 33")
        now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        stream = {"name": title, "stream_id": "33"}
        def ingest():
            return normalize_stream(stream, "10", "US| DAZN PPV", config(), now=now)["event"]

        first = ingest()
        self.assertEqual("2026-12-11T19:30:00Z", first["start_utc"])
        self.assertEqual("2026-12-11T21:30:00Z", first["end_utc"])
        stream["epg_start"] = "2026-12-11T19:45:00Z"
        self.assertEqual("2026-12-11T19:45:00Z", ingest()["start_utc"])
        self.assertEqual(first["id"], ingest()["id"])
        self.assertIsNone(parse_start_from_name(title.replace("(GMT)", "(XYZ)"), "UTC", now))
        self.assertIsNone(parse_start_from_name(title, "UTC", now + timedelta(days=30)))

    def test_nba_pass_pipe_date_uses_explicit_edt_and_bounded_window(self):
        name = ("NEXT | UTA - JAZZ VS POR - TRAIL BLAZERS | Sat 31 Oct 14:00 EDT (US) "
                "| 8K EXCLUSIVE | US: NBA PASS PPV 1")
        now = datetime(2026, 10, 31, 8, tzinfo=timezone.utc)
        expected = datetime(2026, 10, 31, 18, tzinfo=timezone.utc)
        self.assertEqual(expected, parse_start_from_name(
            name, "UTC", now=now, event_window_days=7))
        normalized = normalize_stream({"stream_id": "nba-pass-1", "name": name},
                                      "2094", "US| NBA PASS PPV ⁸ᴷ", config(), now=now)
        self.assertIsNotNone(normalized)
        self.assertEqual("2026-10-31T18:00:00Z", normalized["event"]["start_utc"])
        self.assertIsNone(parse_start_from_name(
            name, "UTC", now=datetime(2026, 11, 20, tzinfo=timezone.utc),
            event_window_days=7))
        self.assertIsNone(parse_start_from_name(
            name.replace("EDT", "XYZ"), "UTC", now=now, event_window_days=7))

    def test_clock_only_pro_slot_requires_unique_fixture_and_correct_home_team(self):
        from xtream_team_fixtures import ensure_schema as ensure_fixture_schema, load
        now = datetime(2026, 12, 12, 15, tzinfo=timezone.utc)
        game = {"id": "1", "away": ["Buffalo Bills", "Bills"], "home": ["Green Bay Packers", "Packers"],
                "start": "2026-12-14T01:20:00+00:00"}
        title = "NFL | 14 - SNF 8:20pm Bills at Packers"
        def normalized(name=title, games=(game,), category="US| NFL PPV", **fields):
            return normalize_stream(dict(name=name, stream_id="14", **fields), "597", category,
                                    config(), now, team_fixtures={"NFL": games})
        event = normalized()["event"]
        self.assertEqual("2026-12-14T01:20:00Z", event["start_utc"])
        self.assertEqual("Buffalo Bills at Green Bay Packers", event["title"])
        self.assertEqual("NFL", json.loads(event["raw_attributes_json"])["league"])
        for before, after in (("SNF", "MNF"), ("8:20", "8:30"), ("Bills at Packers", "Packers at Bills"),
                              ("Bills", "Bills Replay")):
            self.assertIsNone(normalized(title.replace(before, after)))
        self.assertIsNone(normalized(category="US| NFL REPLAY"))
        self.assertIsNone(normalized(games=[game, dict(game, id="2")]))
        peacock = "US (Peacock 031) | Bills vs. Packers (2026-12-13 19:00:00)"
        self.assertEqual(event["start_utc"], normalized(peacock)["event"]["start_utc"])
        self.assertEqual("2026-12-14T00:30:00Z", normalized(peacock, epg_start="2026-12-14T00:30:00Z")["event"]["start_utc"])
        with sqlite3.connect(":memory:") as conn:
            ensure_fixture_schema(conn)
            conn.execute("INSERT INTO xtream_team_fixture_cache VALUES(?,?,?)", ("NFL", now.isoformat(), json.dumps([game])))
            self.assertEqual({"NFL": [game]}, load(conn, now))
            self.assertEqual({}, load(conn, now + timedelta(days=2)))

    def test_espn_hockey_broadcasts_match_one_verified_nhl_game(self):
        now = datetime(2026, 12, 12, 15, tzinfo=timezone.utc)
        game = {"id": "1", "away": ["Anaheim Ducks", "Ducks"], "home": ["Buffalo Sabres", "Sabres"],
                "start": "2026-12-13T00:00:00+00:00"}
        for label in ("Hockey", "NHL"):
            for feed in ("Ducks", "Sabres"):
                name = f"US (ESPN+ 492) | {label}: Ducks vs. Sabres ({feed} Broadcast) (2026-12-12 19:00:25)"
                result = normalize_stream({"name": name, "stream_id": feed}, "10", "US| ESPN+ PPV",
                                          config(), now, team_fixtures={"NHL": [game]})
                self.assertEqual("Anaheim Ducks at Buffalo Sabres", result["event"]["title"])
                self.assertEqual("2026-12-13T00:00:00Z", result["event"]["start_utc"])
                self.assertEqual("NHL", json.loads(result["event"]["raw_attributes_json"])["league"])
        bad = name.replace("Sabres Broadcast", "Rangers Broadcast")
        result = normalize_stream({"name": bad, "stream_id": "x"}, "10", "US| ESPN+ PPV",
                                  config(), now, team_fixtures={"NHL": [game]})
        self.assertNotIn("league", json.loads(result["event"]["raw_attributes_json"]))

    def test_yearless_dates_choose_previous_or_next_year_at_boundary(self):
        previous = parse_start_from_name(
            "NHL | 12/31 11pm Capitals at Rangers",
            "America/New_York",
            now=datetime(2027, 1, 1, 0, 30, tzinfo=ZoneInfo("America/New_York")),
            event_window_days=7,
        )
        following = parse_start_from_name(
            "NHL | 1/1 1am Capitals at Rangers",
            "America/New_York",
            now=datetime(2026, 12, 31, 23, 30, tzinfo=ZoneInfo("America/New_York")),
            event_window_days=7,
        )
        self.assertEqual(previous, datetime(2027, 1, 1, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(following, datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc))

    def test_yearless_date_outside_import_window_is_rejected(self):
        self.assertIsNone(parse_start_from_name(
            "NHL | 8/29 7pm Capitals at Rangers",
            "America/New_York",
            now=datetime(2027, 1, 1, tzinfo=ZoneInfo("America/New_York")),
            event_window_days=7,
        ))

    def test_explicit_dates_outside_import_window_are_rejected(self):
        now = datetime(2026, 9, 2, 12, tzinfo=timezone.utc)
        self.assertIsNone(parse_start_from_name(
            "NBA | 2025-01-18 00:20 Knicks x Timberwolves", "America/New_York", now=now, event_window_days=7
        ))
        self.assertIsNone(normalize_stream(
            {"stream_id": 2098, "name": "WNBA | 2098-12-31 18:00 Placeholder"},
            "10", "WNBA PPV", config(), now=now,
        ))

    def test_floracing_textual_date_uses_configured_timezone_and_year_inference(self):
        now = datetime(2026, 9, 2, 12, tzinfo=timezone.utc)
        parsed = parse_start_from_name(
            "Short Track Super Series at Afton @ Sep 3 6:00 PM :Flo Racing 03",
            "America/New_York", now=now, event_window_days=7,
        )
        self.assertEqual(datetime(2026, 9, 3, 22, 0, tzinfo=timezone.utc), parsed)

    def test_time_only_name_is_not_assigned_a_date(self):
        self.assertIsNone(parse_start_from_name("NHL | Capitals @ Lightning | 7:00 PM"))
        self.assertIsNone(normalize_stream(
            {"stream_id": 1, "name": "NFL | Commanders at Ravens | 7:00 PM"},
            "10", "NFL", config(),
        ))

    def test_stream_url_encoding_and_redaction(self):
        cfg = config(category_ids=("10",))
        url = build_stream_url(cfg, "55/6", "ts")
        self.assertEqual(
            url,
            "http://provider.example:8080/user%20name/p%40ss%2Fword/55%2F6.ts",
        )
        diagnostic = f"raw=user name:p@ss/word url={url}"
        redacted = redact_credentials(diagnostic, cfg)
        self.assertNotIn("user name", redacted)
        self.assertNotIn("p@ss/word", redacted)
        self.assertNotIn("user%20name", redacted)
        self.assertNotIn("p%40ss%2Fword", redacted)

    def test_saved_ui_value_overrides_false_environment_default(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE user_preferences (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT INTO user_preferences VALUES ('setting:xtream_enabled', 'true')"
        )
        loaded = load_config(conn, {
            "XTREAM_ENABLED": "false",
            "XTREAM_USERNAME": "user",
            "XTREAM_PASSWORD": "password",
        })
        self.assertTrue(loaded.enabled)


class XtreamStreamingPipelineTest(unittest.TestCase):
    def test_next_category_imports_while_previous_resolution_is_running(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "fruit.db"
            cfg = config(timezone_name="UTC")
            start = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp())
            deterministic_started = threading.Event()
            second_imported = threading.Event()
            overlap_confirmed = threading.Event()

            class Client:
                def __init__(self):
                    self.config = cfg
                    self.metadata_configs = (cfg,)
                    self.session = Mock()

                def get_live_categories(self):
                    return [{"category_id": category_id, "category_name": "NHL"}
                            for category_id in cfg.category_ids]

                def get_live_streams(self, category_id):
                    if category_id == "20":
                        self_test.assertTrue(deterministic_started.wait(timeout=2))
                    return [{"stream_id": category_id, "name": "NHL | Rangers @ Bruins",
                             "start_timestamp": start, "end_timestamp": start + 7200,
                             "container_extension": "ts"}]

            self_test = self

            def fake_sync(_conn, *, _pass, event_ids, **_kwargs):
                if _pass == "deterministic" and stable_event_id("10", "10") in event_ids:
                    deterministic_started.set()
                    if second_imported.wait(timeout=2):
                        overlap_confirmed.set()
                return {"records": len(event_ids), "completed": len(event_ids),
                        "resolved": len(event_ids), "pass_name": _pass}

            actual_ingest = ingest_payload

            def recording_ingest(conn, categories, streams, *args, **kwargs):
                chunk = actual_ingest(conn, categories, streams, *args, **kwargs)
                if categories[0]["category_id"] == "20":
                    second_imported.set()
                return chunk

            pool = Mock()
            pool.accounts = ()
            pool.check_accounts.return_value = {"capacity": 0}
            with patch("xtream_pool.XtreamPool", return_value=pool), \
                 patch("xtream_ingest.load_metadata_configs", return_value=(cfg,)), \
                 patch("xtream_ingest.ingest_payload", side_effect=recording_ingest), \
                 patch("sports_metadata.sync_legacy_events", side_effect=fake_sync), \
                 patch("xtream_epg.refresh_epg", return_value={}):
                result = run(db_path, client_factory=lambda _cfg: Client())
            self.assertEqual(2, result["imported"])
            self.assertTrue(second_imported.is_set())
            self.assertTrue(overlap_confirmed.is_set(),
                            "The next category waited for deterministic resolution")

    def test_import_and_resolution_start_before_next_category_finishes_fetching(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "fruit.db"
            cfg = config(timezone_name="UTC")
            start = int((datetime.now(timezone.utc) + timedelta(days=1)).timestamp())
            ai_started = threading.Event()
            observed = []
            test_case = self

            class Client:
                def __init__(self):
                    self.config = cfg
                    self.metadata_configs = (cfg,)
                    self.session = Mock()

                def get_live_categories(self):
                    return [{"category_id": "10", "category_name": "NHL"},
                            {"category_id": "20", "category_name": "NHL"}]

                def get_live_streams(self, category_id):
                    if category_id == "20":
                        read_conn = sqlite3.connect(db_path)
                        try:
                            test_case.assertIsNotNone(read_conn.execute(
                                "SELECT 1 FROM events WHERE id=?",
                                (stable_event_id("10", "10"),),
                            ).fetchone(), "First category was not imported")
                        finally:
                            read_conn.close()
                        test_case.assertTrue(ai_started.wait(timeout=2),
                                             "AI did not start after the first deterministic pass")
                        observed.append("second_fetch_after_first_ai")
                    return [{"stream_id": category_id, "name": "NHL | Rangers @ Bruins",
                             "start_timestamp": start, "end_timestamp": start + 7200,
                             "container_extension": "ts"}]

                def get_short_epg(self, _stream_id):
                    return []

            def fake_sync(_conn, *, _pass, event_ids, **_kwargs):
                observed.append(_pass)
                if _pass == "ai":
                    ai_started.set()
                return {"records": len(event_ids), "completed": len(event_ids),
                        "resolved": len(event_ids), "pass_name": _pass}

            pool = Mock()
            pool.accounts = ()
            pool.check_accounts.return_value = {"capacity": 0}
            with patch("xtream_pool.XtreamPool", return_value=pool), \
                 patch("xtream_ingest.load_metadata_configs", return_value=(cfg,)), \
                 patch("sports_metadata.sync_legacy_events", side_effect=fake_sync), \
                 patch("xtream_epg.refresh_epg", return_value={}):
                result = run(db_path, client_factory=lambda _cfg: Client(),
                             canonical_ai_mode="bounded")
            self.assertEqual(2, result["imported"])
            self.assertIn("second_fetch_after_first_ai", observed)
            self.assertLess(observed.index("deterministic"), observed.index("ai"))


class XtreamStaleHandlingTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn)
        self.cfg = config(category_ids=("10",), timezone_name="UTC")
        self.categories = [{"category_id": "10", "category_name": "Sports"}]

    def stream(self, stream_id):
        start = int(datetime(2026, 8, 30, 18, tzinfo=timezone.utc).timestamp())
        return {
            "stream_id": stream_id,
            "name": f"Event {stream_id}",
            "start_timestamp": start,
            "end_timestamp": start + 7200,
            "container_extension": "ts",
        }

    def test_placeholder_stream_with_real_epg_is_imported(self):
        start = int(datetime(2026, 8, 30, 18, tzinfo=timezone.utc).timestamp())
        result = ingest_payload(
            self.conn,
            self.categories,
            {"10": [{
                "stream_id": 9,
                "name": "- NO EVENT STREAMING - | NHL PPV 09",
                "xtream_epg": {
                    "title": "NHL | Capitals @ Lightning",
                    "description": "NHL live coverage",
                    "start_timestamp": str(start),
                    "stop_timestamp": str(start + 7200),
                },
                "container_extension": "ts",
            }]},
            self.cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
        )

        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["skipped_placeholder"], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT title FROM events WHERE id=?", (stable_event_id("10", 9),)
            ).fetchone()[0],
            "NHL | Capitals @ Lightning",
        )

    def test_category_results_expose_safe_per_category_counts(self):
        cfg = config(category_ids=("10", "20"), timezone_name="UTC")
        progress = []
        result = ingest_payload(
            self.conn,
            [
                {"category_id": "10", "category_name": "Hockey"},
                {"category_id": "20", "category_name": "No-event feeds"},
            ],
            {
                "10": [self.stream(1)],
                "20": [{"stream_id": 2, "name": "NO EVENT", "container_extension": "ts"}],
            },
            cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
            progress_callback=lambda category_id, status, **_fields: progress.append((category_id, status)),
        )

        self.assertEqual([("10", "normalizing"), ("20", "normalizing")], progress)
        self.assertEqual(result["category_results"], [
            {"category_id": "10", "category_name": "Hockey", "streams_fetched": 1,
             "events_recognized": 1, "skipped_placeholder": 0, "skipped_unparseable": 0},
            {"category_id": "20", "category_name": "No-event feeds", "streams_fetched": 1,
             "events_recognized": 0, "skipped_placeholder": 1, "skipped_unparseable": 0},
        ])

    def test_stale_cleanup_is_xtream_scoped(self):
        ingest_payload(
            self.conn, self.categories, {"10": [self.stream(1), self.stream(2)]}, self.cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
        )
        self.conn.execute(
            "INSERT INTO events (id, pvid, title, start_utc, end_utc, raw_attributes_json) "
            "VALUES ('other-event', 'other', 'Other', '2026-09-01T00:00:00Z', "
            "'2026-09-01T01:00:00Z', '{}')"
        )
        self.conn.execute(
            "INSERT INTO playables (event_id, playable_id, provider, logical_service) "
            "VALUES ('other-event', 'other-playable', 'peacock', 'peacock')"
        )
        self.conn.commit()

        result = ingest_payload(
            self.conn, self.categories, {"10": [self.stream(1)]}, self.cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
        )
        self.assertEqual(result["stale_removed"], 1)
        xtream_count = self.conn.execute(
            "SELECT COUNT(*) FROM playables WHERE provider='xtream'"
        ).fetchone()[0]
        other_count = self.conn.execute(
            "SELECT COUNT(*) FROM playables WHERE provider='peacock'"
        ).fetchone()[0]
        self.assertEqual(xtream_count, 1)
        self.assertEqual(other_count, 1)
        self.assertIsNotNone(
            self.conn.execute("SELECT 1 FROM events WHERE id='other-event'").fetchone()
        )

    def test_partial_snapshot_preserves_unfetched_category_rows(self):
        cfg = config(category_ids=("10", "20"), timezone_name="UTC")
        categories = [
            {"category_id": "10", "category_name": "MLB PPV"},
            {"category_id": "20", "category_name": "Retired category"},
        ]
        ingest_payload(
            self.conn,
            categories,
            {"10": [self.stream(1)], "20": [self.stream(2)]},
            cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
        )

        result = ingest_payload(
            self.conn,
            categories,
            {"10": [self.stream(3)]},
            cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
            reconciled_category_ids=("10",),
        )

        self.assertEqual(result["stale_removed"], 1)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM events WHERE id=?", (stable_event_id("10", 1),)
        ).fetchone())
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM events WHERE id=?", (stable_event_id("20", 2),)
        ).fetchone())
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM events WHERE id=?", (stable_event_id("10", 3),)
        ).fetchone())

    def test_observed_but_unparseable_stream_expires_prior_normalized_row(self):
        ingest_payload(
            self.conn, self.categories, {"10": [self.stream(7)]}, self.cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
        )
        result = ingest_payload(
            self.conn,
            self.categories,
            {"10": [{
                "stream_id": 7,
                "name": "NHL | Capitals at Rangers | 7pm",
                "container_extension": "ts",
            }]},
            self.cfg,
            now=datetime(2026, 8, 29, tzinfo=timezone.utc),
        )
        self.assertEqual(result["observed_upstream"], 1)
        self.assertEqual(result["normalized"], 0)
        self.assertEqual(result["stale_removed"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM playables WHERE provider='xtream'").fetchone()[0],
            0,
        )
        self.assertIsNone(
            self.conn.execute(
                "SELECT 1 FROM events WHERE id=?", (stable_event_id("10", 7),)
            ).fetchone()
        )


if __name__ == "__main__":
    unittest.main()
