"""Unit tests. They talk to a fake HTTP server on 127.0.0.1 and never reach the network."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# The fake server is local: never send these requests through a proxy.
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

import youtubetranscript_net as ytt  # noqa: E402
from youtubetranscript_net import (  # noqa: E402
    TranscriptJob,
    TranscriptResult,
    YouTubeTranscript,
    YouTubeTranscriptError,
)
from youtubetranscript_net.client import _parse_retry_after  # noqa: E402

KEY = "ytt_unit_test_key_0000000000000000000000000"
VIDEO = "jNQXAC9IVRw"
JOB_ID = "11111111-1111-4111-8111-111111111111"
BATCH_ID = "22222222-2222-4222-8222-222222222222"


class Resp:
    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        headers: Optional[Dict[str, str]] = None,
        delay: float = 0.0,
    ) -> None:
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.delay = delay

    def payload(self) -> bytes:
        if self.body is None:
            return b""
        if isinstance(self.body, bytes):
            return self.body
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        return json.dumps(self.body).encode("utf-8")


def err(status: int, code: str, message: str = "boom", headers: Optional[Dict[str, str]] = None, **extra: Any) -> Resp:
    return Resp(status, {"error": {"code": code, "message": message, **extra}}, headers)


class Recorded:
    def __init__(self, method: str, target: str, headers: Any, body: bytes) -> None:
        self.method = method
        self.target = target
        split = urlsplit(target)
        self.path = split.path
        self.query = {k: v[0] for k, v in parse_qs(split.query, keep_blank_values=True).items()}
        self.headers = headers
        self.body = body

    @property
    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class FakeServer:
    """Serves scripted responses. A route's responses are used in order; the last
    one repeats. Unknown routes answer 404 NO_ROUTE."""

    def __init__(self) -> None:
        self.routes: Dict[Any, List[Resp]] = {}
        self.requests: List[Recorded] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                rec = Recorded(self.command, self.path, self.headers, body)
                with outer._lock:
                    outer.requests.append(rec)
                    queue = outer.routes.get((rec.method, rec.path))
                    if queue is None:
                        resp = err(404, "NO_ROUTE", f"{rec.method} {rec.path}")
                    else:
                        resp = queue.pop(0) if len(queue) > 1 else queue[0]
                if resp.delay:
                    time.sleep(resp.delay)
                payload = resp.payload()
                try:
                    self.send_response(resp.status)
                    headers = dict(resp.headers)
                    headers.setdefault("Content-Type", "application/json")
                    headers["Content-Length"] = str(len(payload))
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = do_DELETE = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def on(self, method: str, path: str, *responses: Resp) -> None:
        self.routes[(method, path)] = list(responses)

    def calls(self, method: str, path: str) -> List[Recorded]:
        return [r for r in self.requests if r.method == method and r.path == path]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def success_json(**over: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "status": "success",
        "jobId": JOB_ID,
        "cached": False,
        "language": "en",
        "format": "json",
        "metadataStatus": "complete",
        "lengthSeconds": 19,
        "lengthText": "0:19",
        "transcript": {
            "platform": "youtube",
            "externalId": VIDEO,
            "lang": "en",
            "origin": "original",
            "title": "Me at the zoo",
            "channel": "jawed",
            "durationSec": 19,
            "segments": [
                {"text": "All right, so here we are", "start": 1.2, "duration": 2.16},
                {"text": "in front of the elephants", "start": 3.36, "duration": 1.8},
            ],
            "futureField": 1,
        },
        "unknownTopLevel": True,
    }
    data.update(over)
    return data


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        self.sleeps: List[float] = []

    def client(self, **kwargs: Any) -> YouTubeTranscript:
        client = YouTubeTranscript(api_key=KEY, base_url=self.server.url, **kwargs)
        client._http.sleep = self.sleeps.append
        client._http.jitter = lambda: 0.1
        return client


class ConstructionTests(unittest.TestCase):
    def test_missing_key_raises_before_any_request(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YTT_API_KEY", None)
            with self.assertRaises(YouTubeTranscriptError) as cm:
                YouTubeTranscript()
        self.assertEqual(cm.exception.code, "API_KEY_REQUIRED")
        self.assertEqual(cm.exception.status, 0)

    def test_empty_env_key_counts_as_missing(self) -> None:
        with mock.patch.dict(os.environ, {"YTT_API_KEY": ""}):
            with self.assertRaises(YouTubeTranscriptError) as cm:
                YouTubeTranscript()
        self.assertEqual(cm.exception.code, "API_KEY_REQUIRED")

    def test_key_and_base_url_from_environment(self) -> None:
        with mock.patch.dict(os.environ, {"YTT_API_KEY": KEY, "YTT_BASE_URL": "http://example.test/"}):
            client = YouTubeTranscript()
        self.assertEqual(client.base_url, "http://example.test")
        self.assertEqual(client._http.api_key, KEY)

    def test_arguments_beat_environment_and_default_base_url(self) -> None:
        with mock.patch.dict(os.environ, {"YTT_API_KEY": "from-env", "YTT_BASE_URL": "http://env.test"}):
            client = YouTubeTranscript(api_key="explicit", base_url="http://arg.test///")
        self.assertEqual(client._http.api_key, "explicit")
        self.assertEqual(client.base_url, "http://arg.test")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("YTT_BASE_URL", None)
            self.assertEqual(YouTubeTranscript(api_key="k").base_url, "https://api.youtubetranscript.net")

    def test_defaults(self) -> None:
        client = YouTubeTranscript(api_key="k")
        self.assertEqual(client._http.timeout, 60.0)
        self.assertEqual(client._http.max_retries, 2)

    def test_version_matches_pyproject(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(r'^version = "([^"]+)"', text, re.M)
        assert match is not None
        self.assertEqual(match.group(1), ytt.__version__)
        self.assertEqual(ytt.USER_AGENT, f"youtubetranscript-net-python/{ytt.__version__}")


class HeaderTests(Base):
    def test_get_headers(self) -> None:
        self.server.on("GET", "/v1/usage", Resp(200, {"credits": {"available": 3}}))
        self.client().account.usage()
        req = self.server.requests[0]
        self.assertEqual(req.headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(req.headers["User-Agent"], "youtubetranscript-net-python/0.1.0")
        self.assertEqual(req.headers["Accept"], "application/json")
        self.assertIsNone(req.headers.get("Content-Type"))
        self.assertIsNone(req.headers.get("Idempotency-Key"))

    def test_post_headers_and_body(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, success_json()))
        self.client().transcripts.get(VIDEO)
        req = self.server.requests[0]
        self.assertEqual(req.headers["Content-Type"], "application/json")
        self.assertEqual(req.headers["Authorization"], f"Bearer {KEY}")
        self.assertTrue(req.headers["Idempotency-Key"])

    def test_batch_post_has_no_idempotency_key(self) -> None:
        self.server.on("POST", "/v1/batch", Resp(202, {"batch": {"id": BATCH_ID, "status": "pending"}}))
        self.client().batches.create(items=["https://youtu.be/" + VIDEO])
        self.assertIsNone(self.server.requests[0].headers.get("Idempotency-Key"))

    def test_key_never_appears_in_error_text(self) -> None:
        self.server.on("GET", "/v1/usage", err(401, "INVALID_API_KEY", "Invalid API key"))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().account.usage()
        self.assertNotIn(KEY, str(cm.exception))
        self.assertNotIn(KEY, repr(cm.exception))


class ErrorMappingTests(Base):
    def test_json_error_body(self) -> None:
        self.server.on(
            "GET",
            "/v1/transcript/info",
            err(
                400,
                "INVALID_VIDEO",
                "Could not resolve a supported platform from url",
                {"X-Request-Id": "req_123"},
                availableLanguages=["en", "de"],
            ),
        )
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.info("nope")
        error = cm.exception
        self.assertEqual(error.status, 400)
        self.assertEqual(error.code, "INVALID_VIDEO")
        self.assertEqual(error.message, "Could not resolve a supported platform from url")
        self.assertEqual(error.request_id, "req_123")
        self.assertIsNone(error.retry_after)
        self.assertEqual(error.details["availableLanguages"], ["en", "de"])  # type: ignore[index]
        self.assertFalse(error.retryable)
        self.assertEqual(len(self.server.requests), 1)  # 400 is not retried

    def test_details_carry_credit_fields(self) -> None:
        self.server.on(
            "POST",
            "/v1/transcript",
            err(409, "CREDITS_CONFIRMATION_REQUIRED", "costs 12", creditsRequired=12, creditsAvailable=15),
        )
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.get(VIDEO)
        self.assertEqual(cm.exception.details["creditsRequired"], 12)  # type: ignore[index]
        self.assertEqual(cm.exception.status, 409)

    def test_retry_after_header_is_parsed(self) -> None:
        self.server.on("GET", "/v1/usage", err(429, "RATE_LIMITED", "slow down", {"Retry-After": "7"}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client(max_retries=0).account.usage()
        self.assertEqual(cm.exception.retry_after, 7.0)
        self.assertEqual(cm.exception.code, "RATE_LIMITED")
        self.assertTrue(cm.exception.retryable)

    def test_retry_after_http_date(self) -> None:
        seconds = _parse_retry_after("Wed, 21 Oct 2099 07:28:00 GMT")
        assert seconds is not None
        self.assertGreater(seconds, 1000)
        self.assertIsNone(_parse_retry_after("soon"))
        self.assertIsNone(_parse_retry_after(None))

    def test_non_json_error_uses_http_code(self) -> None:
        self.server.on("GET", "/v1/usage", Resp(502, "<html>Bad Gateway</html>", {"Content-Type": "text/html"}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client(max_retries=0).account.usage()
        self.assertEqual(cm.exception.code, "HTTP_502")
        self.assertEqual(cm.exception.status, 502)
        self.assertTrue(cm.exception.retryable)
        self.assertIsNone(cm.exception.details)

    def test_json_without_error_object_uses_http_code(self) -> None:
        self.server.on("GET", "/v1/usage", Resp(400, {"unexpected": True}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().account.usage()
        self.assertEqual(cm.exception.code, "HTTP_400")

    def test_success_with_non_json_body(self) -> None:
        self.server.on("GET", "/v1/usage", Resp(200, "not json", {"Content-Type": "text/plain"}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().account.usage()
        self.assertEqual(cm.exception.code, "INVALID_RESPONSE")
        self.assertEqual(cm.exception.status, 200)

    def test_network_error(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        client = YouTubeTranscript(api_key=KEY, base_url=f"http://127.0.0.1:{port}", max_retries=0)
        with self.assertRaises(YouTubeTranscriptError) as cm:
            client.account.usage()
        self.assertEqual(cm.exception.code, "NETWORK_ERROR")
        self.assertEqual(cm.exception.status, 0)
        self.assertTrue(cm.exception.retryable)

    def test_network_error_is_retried_for_get(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        client = YouTubeTranscript(api_key=KEY, base_url=f"http://127.0.0.1:{port}", max_retries=2)
        client._http.sleep = self.sleeps.append
        client._http.jitter = lambda: 0.0
        with self.assertRaises(YouTubeTranscriptError):
            client.account.usage()
        self.assertEqual(self.sleeps, [0.5, 1.0])

    def test_timeout(self) -> None:
        self.server.on("GET", "/v1/usage", Resp(200, {}, delay=1.5))
        client = self.client(timeout=0.3, max_retries=0)
        started = time.monotonic()
        with self.assertRaises(YouTubeTranscriptError) as cm:
            client.account.usage()
        self.assertLess(time.monotonic() - started, 1.2)
        self.assertEqual(cm.exception.code, "TIMEOUT")
        self.assertEqual(cm.exception.status, 0)
        self.assertFalse(cm.exception.retryable)

    def test_timeout_is_not_retried(self) -> None:
        self.server.on("GET", "/v1/usage", Resp(200, {}, delay=1.0))
        client = self.client(timeout=0.2, max_retries=2)
        with self.assertRaises(YouTubeTranscriptError):
            client.account.usage()
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.sleeps, [])

    def test_retryable_table(self) -> None:
        cases = [
            (429, "RATE_LIMITED", True),
            (500, "X", True),
            (502, "HTTP_502", True),
            (503, "X", True),
            (0, "NETWORK_ERROR", True),
            (0, "TIMEOUT", False),
            (400, "INVALID_VIDEO", False),
            (401, "INVALID_API_KEY", False),
            (402, "INSUFFICIENT_CREDITS", False),
            (404, "NO_TRANSCRIPT", False),
            (409, "X", False),
            (422, "X", False),
            (0, "INVALID_REQUEST", False),
        ]
        for status, code, expected in cases:
            with self.subTest(status=status, code=code):
                self.assertEqual(YouTubeTranscriptError("m", status=status, code=code).retryable, expected)


class RetryTests(Base):
    def test_get_retries_5xx_then_succeeds(self) -> None:
        self.server.on("GET", "/v1/usage", err(503, "UNAVAILABLE"), err(500, "X"), Resp(200, {"credits": {"available": 3}}))
        data = self.client().account.usage()
        self.assertEqual(data["credits"]["available"], 3)
        self.assertEqual(len(self.server.requests), 3)
        # 0.5 * 2^attempt plus the (stubbed) jitter
        self.assertEqual(self.sleeps, [0.6, 1.1])

    def test_get_gives_up_after_max_retries(self) -> None:
        self.server.on("GET", "/v1/usage", err(500, "BOOM"))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client(max_retries=2).account.usage()
        self.assertEqual(cm.exception.code, "BOOM")
        self.assertEqual(len(self.server.requests), 3)

    def test_max_retries_zero_sends_once(self) -> None:
        self.server.on("GET", "/v1/usage", err(500, "BOOM"))
        with self.assertRaises(YouTubeTranscriptError):
            self.client(max_retries=0).account.usage()
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.sleeps, [])

    def test_client_errors_are_not_retried(self) -> None:
        self.server.on("GET", "/v1/usage", err(404, "NO_TRANSCRIPT"))
        with self.assertRaises(YouTubeTranscriptError):
            self.client().account.usage()
        self.assertEqual(len(self.server.requests), 1)

    def test_retry_after_is_used_for_the_wait(self) -> None:
        self.server.on("GET", "/v1/usage", err(429, "RATE_LIMITED", headers={"Retry-After": "2"}), Resp(200, {"ok": 1}))
        self.client().account.usage()
        self.assertEqual(self.sleeps, [2.0])

    def test_retry_after_is_capped_at_60_seconds(self) -> None:
        self.server.on("GET", "/v1/usage", err(429, "RATE_LIMITED", headers={"Retry-After": "999"}), Resp(200, {"ok": 1}))
        self.client().account.usage()
        self.assertEqual(self.sleeps, [60.0])

    def test_backoff_jitter_stays_within_250ms(self) -> None:
        self.server.on("GET", "/v1/usage", err(500, "X"), Resp(200, {"ok": 1}))
        client = YouTubeTranscript(api_key=KEY, base_url=self.server.url)
        client._http.sleep = self.sleeps.append
        client.account.usage()
        self.assertGreaterEqual(self.sleeps[0], 0.5)
        self.assertLess(self.sleeps[0], 0.75)

    def test_delete_is_retried(self) -> None:
        path = f"/v1/library/transcripts/youtube/{VIDEO}"
        self.server.on("DELETE", path, err(500, "X"), Resp(200, {"removed": True}))
        self.assertEqual(self.client().transcripts.delete(VIDEO), {"removed": True})
        self.assertEqual(len(self.server.calls("DELETE", path)), 2)

    def test_batch_delete_is_retried(self) -> None:
        path = f"/v1/library/batches/{BATCH_ID}"
        self.server.on("DELETE", path, err(502, "X"), Resp(200, {"removed": True}))
        self.assertEqual(self.client().batches.delete(BATCH_ID), {"removed": True})
        self.assertEqual(len(self.server.calls("DELETE", path)), 2)

    def test_transcript_post_retries_with_the_same_idempotency_key(self) -> None:
        self.server.on("POST", "/v1/transcript", err(500, "X"), err(429, "RATE_LIMITED"), Resp(200, success_json()))
        result = self.client().transcripts.get(VIDEO)
        self.assertEqual(result.status, "success")
        calls = self.server.calls("POST", "/v1/transcript")
        self.assertEqual(len(calls), 3)
        keys = {c.headers["Idempotency-Key"] for c in calls}
        self.assertEqual(len(keys), 1)
        self.assertEqual(uuid.UUID(keys.pop()).version, 4)
        self.assertEqual({c.body for c in calls}.__len__(), 1)  # identical bodies

    def test_each_call_gets_a_new_idempotency_key(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, success_json()))
        client = self.client()
        client.transcripts.get(VIDEO)
        client.transcripts.submit(VIDEO)
        keys = [r.headers["Idempotency-Key"] for r in self.server.requests]
        self.assertEqual(len(set(keys)), 2)

    def test_submit_retries_with_the_same_key(self) -> None:
        self.server.on("POST", "/v1/transcript", err(503, "X"), Resp(202, {"status": "pending", "jobId": JOB_ID}))
        job = self.client().transcripts.submit(VIDEO)
        self.assertIsInstance(job, TranscriptJob)
        calls = self.server.calls("POST", "/v1/transcript")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].headers["Idempotency-Key"], calls[1].headers["Idempotency-Key"])

    def test_batch_create_is_never_retried(self) -> None:
        self.server.on("POST", "/v1/batch", err(500, "BOOM"), Resp(202, {"batch": {"id": BATCH_ID}}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().batches.create(items=["a"])
        self.assertEqual(cm.exception.code, "BOOM")
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.sleeps, [])

    def test_batch_create_429_is_never_retried(self) -> None:
        self.server.on("POST", "/v1/batch", err(429, "RATE_LIMITED", headers={"Retry-After": "1"}))
        with self.assertRaises(YouTubeTranscriptError):
            self.client().batches.create(playlist="PL123")
        self.assertEqual(len(self.server.requests), 1)

    def test_batch_retry_is_never_retried(self) -> None:
        path = f"/v1/batch/{BATCH_ID}/retry"
        self.server.on("POST", path, err(503, "X"), Resp(200, {"retried": 1}))
        with self.assertRaises(YouTubeTranscriptError):
            self.client().batches.retry(BATCH_ID)
        self.assertEqual(len(self.server.calls("POST", path)), 1)

    def test_batch_retry_success_has_no_body(self) -> None:
        path = f"/v1/batch/{BATCH_ID}/retry"
        self.server.on("POST", path, Resp(200, {"batch": {"id": BATCH_ID}, "retried": 2, "credits": 4}))
        data = self.client().batches.retry(BATCH_ID)
        self.assertEqual((data["retried"], data["credits"]), (2, 4))
        self.assertEqual(self.server.requests[0].body, b"")


class TranscriptTests(Base):
    def test_get_returns_a_typed_result(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, success_json()))
        result = self.client().transcripts.get(VIDEO)
        self.assertIsInstance(result, TranscriptResult)
        self.assertEqual(result.status, "success")
        self.assertEqual(result.job_id, JOB_ID)
        self.assertEqual(result.language, "en")
        self.assertEqual(result.format, "json")
        self.assertIs(result.cached, False)
        self.assertEqual(result.length_seconds, 19)
        self.assertEqual(result.length_text, "0:19")
        assert result.transcript is not None
        self.assertEqual(result.transcript.platform, "youtube")
        self.assertEqual(result.transcript.external_id, VIDEO)
        self.assertEqual(result.transcript.origin, "original")
        self.assertEqual(result.transcript.title, "Me at the zoo")
        self.assertEqual(result.transcript.duration_sec, 19)
        self.assertEqual(result.transcript.segments[0].start, 1.2)
        self.assertEqual(result.transcript.segments[1].text, "in front of the elephants")
        self.assertIsNone(result.text)
        self.assertIsNone(result.metadata)
        # unknown fields are ignored but kept in raw
        self.assertTrue(result.raw["unknownTopLevel"])
        self.assertEqual(result.transcript.raw["futureField"], 1)

    def test_get_text_format(self) -> None:
        self.server.on(
            "POST",
            "/v1/transcript",
            Resp(200, {"status": "success", "language": "en", "format": "text", "text": "[0:01] hi", "metadata": {"title": "t"}}),
        )
        result = self.client().transcripts.get("https://youtu.be/" + VIDEO, format="text")
        self.assertEqual(result.text, "[0:01] hi")
        self.assertIsNone(result.transcript)
        self.assertEqual(result.metadata, {"title": "t"})

    def test_segments_without_timestamps(self) -> None:
        data = success_json()
        data["transcript"]["segments"] = [{"text": "a"}]
        self.server.on("POST", "/v1/transcript", Resp(200, data))
        result = self.client().transcripts.get(VIDEO, include_timestamp=False)
        assert result.transcript is not None
        self.assertIsNone(result.transcript.segments[0].start)

    def test_get_request_body(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, success_json()))
        self.client().transcripts.get(
            "https://youtu.be/" + VIDEO,
            language="pt-BR,auto",
            format="text",
            include_timestamp=False,
            send_metadata=True,
            confirm_credits=True,
        )
        self.assertEqual(
            self.server.requests[0].json,
            {
                "url": "https://youtu.be/" + VIDEO,
                "waitMs": 10000,
                "language": "pt-BR,auto",
                "format": "text",
                "includeTimestamp": False,
                "sendMetadata": True,
                "confirmCredits": True,
            },
        )

    def test_get_default_body_only_has_url_and_wait(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, success_json()))
        self.client().transcripts.get(VIDEO)
        self.assertEqual(self.server.requests[0].json, {"url": VIDEO, "waitMs": 10000})

    def test_get_polls_a_202_job_until_success(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "pending", "jobId": JOB_ID, "stage": "queued"}))
        job_path = f"/v1/transcript/job/{JOB_ID}"
        self.server.on(
            "GET",
            job_path,
            Resp(200, {"status": "processing", "jobId": JOB_ID, "stage": "asr"}),
            Resp(200, {"status": "pending", "jobId": JOB_ID}),
            Resp(200, success_json()),
        )
        result = self.client().transcripts.get(VIDEO, poll_interval=2.0)
        self.assertEqual(result.status, "success")
        self.assertEqual(len(self.server.calls("GET", job_path)), 3)
        self.assertEqual(len(self.server.calls("POST", "/v1/transcript")), 1)
        self.assertEqual(self.sleeps, [2.0, 2.0, 2.0])
        self.assertEqual(self.server.calls("GET", job_path)[0].headers["Authorization"], f"Bearer {KEY}")

    def test_get_raises_the_job_error_code_when_the_job_fails(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "processing", "jobId": JOB_ID}))
        self.server.on(
            "GET",
            f"/v1/transcript/job/{JOB_ID}",
            Resp(200, {"status": "failed", "jobId": JOB_ID, "error": {"code": "NO_SPEECH", "message": "No speech found."}}),
        )
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.get(VIDEO)
        self.assertEqual(cm.exception.code, "NO_SPEECH")
        self.assertEqual(cm.exception.message, "No speech found.")
        self.assertEqual(cm.exception.job_id, JOB_ID)
        self.assertEqual(cm.exception.details, {"code": "NO_SPEECH", "message": "No speech found."})
        self.assertFalse(cm.exception.retryable)

    def test_failed_job_without_a_code_is_transcript_failed(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "pending", "jobId": JOB_ID}))
        self.server.on("GET", f"/v1/transcript/job/{JOB_ID}", Resp(200, {"status": "failed", "jobId": JOB_ID}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.get(VIDEO)
        self.assertEqual(cm.exception.code, "TRANSCRIPT_FAILED")
        self.assertEqual(cm.exception.job_id, JOB_ID)

    def test_get_times_out_with_the_job_id(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "pending", "jobId": JOB_ID}))
        self.server.on("GET", f"/v1/transcript/job/{JOB_ID}", Resp(200, {"status": "processing", "jobId": JOB_ID}))
        client = self.client()
        client._http.sleep = time.sleep
        started = time.monotonic()
        with self.assertRaises(YouTubeTranscriptError) as cm:
            client.transcripts.get(VIDEO, timeout=0.4, poll_interval=0.05)
        elapsed = time.monotonic() - started
        self.assertEqual(cm.exception.code, "TIMEOUT")
        self.assertEqual(cm.exception.job_id, JOB_ID)
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 2.0)

    def test_429_while_polling_waits_and_continues(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "pending", "jobId": JOB_ID}))
        self.server.on(
            "GET",
            f"/v1/transcript/job/{JOB_ID}",
            err(429, "RATE_LIMITED", headers={"Retry-After": "5"}),
            Resp(200, {"status": "processing", "jobId": JOB_ID}),
            Resp(200, success_json()),
        )
        result = self.client(max_retries=0).transcripts.get(VIDEO, poll_interval=1.0)
        self.assertEqual(result.status, "success")
        self.assertIn(5.0, self.sleeps)

    def test_other_errors_while_polling_are_raised(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "pending", "jobId": JOB_ID}))
        self.server.on("GET", f"/v1/transcript/job/{JOB_ID}", err(404, "NO_TRANSCRIPT", "No such job"))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.get(VIDEO)
        self.assertEqual(cm.exception.code, "NO_TRANSCRIPT")

    def test_get_error_on_post_keeps_job_id_in_details(self) -> None:
        self.server.on("POST", "/v1/transcript", err(404, "NO_TRANSCRIPT", "Extraction failed.", jobId=JOB_ID))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.get(VIDEO)
        self.assertEqual(cm.exception.code, "NO_TRANSCRIPT")
        self.assertEqual(cm.exception.details["jobId"], JOB_ID)  # type: ignore[index]

    def test_get_with_an_unusable_200_raises(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, {"status": "weird"}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.get(VIDEO)
        self.assertEqual(cm.exception.code, "INVALID_RESPONSE")

    def test_submit_returns_the_job_as_is(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(202, {"status": "pending", "jobId": JOB_ID, "stage": "queued"}))
        job = self.client().transcripts.submit(VIDEO, wait_ms=0)
        assert isinstance(job, TranscriptJob)
        self.assertEqual((job.status, job.job_id, job.stage), ("pending", JOB_ID, "queued"))
        self.assertEqual(self.server.requests[0].json, {"url": VIDEO, "waitMs": 0})
        self.assertEqual(len(self.server.requests), 1)

    def test_submit_returns_the_result_when_ready(self) -> None:
        self.server.on("POST", "/v1/transcript", Resp(200, success_json()))
        result = self.client().transcripts.submit(VIDEO)
        self.assertIsInstance(result, TranscriptResult)
        self.assertEqual(self.server.requests[0].json, {"url": VIDEO})

    def test_job_returns_job_or_result(self) -> None:
        path = f"/v1/transcript/job/{JOB_ID}"
        self.server.on("GET", path, Resp(200, {"status": "processing", "jobId": JOB_ID, "stage": "asr"}), Resp(200, success_json()))
        client = self.client()
        first = client.transcripts.job(JOB_ID)
        assert isinstance(first, TranscriptJob)
        self.assertEqual(first.stage, "asr")
        self.assertIsInstance(client.transcripts.job(JOB_ID), TranscriptResult)

    def test_job_failed_is_returned_not_raised(self) -> None:
        self.server.on(
            "GET",
            f"/v1/transcript/job/{JOB_ID}",
            Resp(200, {"status": "failed", "jobId": JOB_ID, "error": {"code": "NO_SPEECH", "message": "m"}}),
        )
        job = self.client().transcripts.job(JOB_ID)
        assert isinstance(job, TranscriptJob)
        self.assertEqual(job.status, "failed")
        assert job.error is not None
        self.assertEqual(job.error["code"], "NO_SPEECH")

    def test_info(self) -> None:
        self.server.on("GET", "/v1/transcript/info", Resp(200, {"title": "Me at the zoo", "availableLanguages": ["en"]}))
        data = self.client().transcripts.info("https://www.youtube.com/watch?v=" + VIDEO)
        self.assertEqual(data["title"], "Me at the zoo")
        self.assertEqual(self.server.requests[0].query, {"url": "https://www.youtube.com/watch?v=" + VIDEO})

    def test_list_query(self) -> None:
        body = {"transcripts": [], "total": 0, "page": 2, "pageSize": 5, "langs": []}
        self.server.on("GET", "/v1/library/transcripts", Resp(200, body))
        data = self.client().transcripts.list(q="zoo", lang="en", sort="title", page=2, page_size=5)
        self.assertEqual(data, body)
        self.assertEqual(self.server.requests[0].query, {"q": "zoo", "lang": "en", "sort": "title", "page": "2", "pageSize": "5"})

    def test_list_without_arguments_sends_no_query(self) -> None:
        self.server.on("GET", "/v1/library/transcripts", Resp(200, {"transcripts": []}))
        self.client().transcripts.list()
        self.assertEqual(self.server.requests[0].target, "/v1/library/transcripts")

    def test_download_returns_text(self) -> None:
        srt = "1\n00:00:01,200 --> 00:00:03,360\nAll right\n"
        self.server.on(
            "GET",
            f"/v1/library/transcripts/youtube/{VIDEO}/download",
            Resp(200, srt, {"Content-Type": "application/x-subrip"}),
        )
        text = self.client().transcripts.download(VIDEO, "srt", language="en")
        self.assertEqual(text, srt)
        self.assertEqual(self.server.requests[0].query, {"format": "srt", "language": "en"})

    def test_download_defaults_to_txt_and_decodes_utf8(self) -> None:
        self.server.on("GET", f"/v1/library/transcripts/youtube/{VIDEO}/download", Resp(200, "héllo 你好", {"Content-Type": "text/plain"}))
        self.assertEqual(self.client().transcripts.download(VIDEO), "héllo 你好")
        self.assertEqual(self.server.requests[0].query, {"format": "txt"})

    def test_download_error_is_mapped(self) -> None:
        self.server.on("GET", f"/v1/library/transcripts/youtube/{VIDEO}/download", err(404, "NO_TRANSCRIPT", "Not in your library"))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().transcripts.download(VIDEO)
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "NO_TRANSCRIPT"))

    def test_video_id_is_percent_encoded_in_paths(self) -> None:
        self.server.on("DELETE", "/v1/library/transcripts/youtube/a%2Fb", Resp(200, {"removed": True}))
        self.client().transcripts.delete("a/b", language="en")
        self.assertEqual(self.server.requests[0].target, "/v1/library/transcripts/youtube/a%2Fb?language=en")

    def test_delete(self) -> None:
        path = f"/v1/library/transcripts/youtube/{VIDEO}"
        self.server.on("DELETE", path, Resp(200, {"removed": True}))
        self.assertEqual(self.client().transcripts.delete(VIDEO), {"removed": True})
        self.assertEqual(self.server.requests[0].target, path)


class BatchTests(Base):
    def test_create_with_items(self) -> None:
        self.server.on("POST", "/v1/batch", Resp(202, {"batch": {"id": BATCH_ID, "status": "pending"}}))
        batch = self.client().batches.create(
            items=["https://www.youtube.com/watch?v=" + VIDEO, "https://youtu.be/9bZkp7q19f0"],
            language="en",
            name="demo",
        )
        self.assertEqual(batch, {"id": BATCH_ID, "status": "pending"})
        self.assertEqual(
            self.server.requests[0].json,
            {
                "items": [{"url": "https://www.youtube.com/watch?v=" + VIDEO}, {"url": "https://youtu.be/9bZkp7q19f0"}],
                "language": "en",
                "name": "demo",
            },
        )

    def test_create_with_playlist_and_channel(self) -> None:
        self.server.on("POST", "/v1/batch", Resp(202, {"batch": {"id": BATCH_ID}}))
        client = self.client()
        client.batches.create(playlist="PL123", limit=10)
        client.batches.create(channel="@someone")
        self.assertEqual(self.server.requests[0].json, {"playlist": "PL123", "limit": 10})
        self.assertEqual(self.server.requests[1].json, {"channel": "@someone"})

    def test_create_needs_exactly_one_source_and_sends_nothing(self) -> None:
        client = self.client()
        bad_calls = [
            {},
            {"items": []},
            {"items": ["a"], "playlist": "p"},
            {"playlist": "p", "channel": "c"},
            {"items": ["a"], "playlist": "p", "channel": "c"},
            {"items": "https://youtu.be/" + VIDEO},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(YouTubeTranscriptError) as cm:
                    client.batches.create(**kwargs)  # type: ignore[arg-type]
                self.assertEqual(cm.exception.code, "INVALID_REQUEST")
                self.assertEqual(cm.exception.status, 0)
        self.assertEqual(self.server.requests, [])

    def test_get_query(self) -> None:
        self.server.on("GET", f"/v1/batch/{BATCH_ID}", Resp(200, {"batch": {"id": BATCH_ID}, "items": [], "nextPageToken": "t"}))
        data = self.client().batches.get(BATCH_ID, max_results=50, page_token="abc")
        self.assertEqual(data["nextPageToken"], "t")
        self.assertEqual(self.server.requests[0].query, {"maxResults": "50", "pageToken": "abc"})

    def test_wait_until_completed(self) -> None:
        path = f"/v1/batch/{BATCH_ID}"
        self.server.on(
            "GET",
            path,
            Resp(200, {"batch": {"id": BATCH_ID, "status": "pending"}, "items": []}),
            Resp(200, {"batch": {"id": BATCH_ID, "status": "processing"}, "items": []}),
            Resp(200, {"batch": {"id": BATCH_ID, "status": "completed"}, "items": [{"id": "i1", "status": "success"}]}),
        )
        data = self.client().batches.wait(BATCH_ID)
        self.assertEqual(data["batch"]["status"], "completed")
        self.assertEqual(data["items"][0]["id"], "i1")
        self.assertEqual(len(self.server.calls("GET", path)), 3)
        self.assertEqual(self.sleeps, [3.0, 3.0])

    def test_wait_returns_on_failed(self) -> None:
        self.server.on("GET", f"/v1/batch/{BATCH_ID}", Resp(200, {"batch": {"id": BATCH_ID, "status": "failed"}, "items": []}))
        self.assertEqual(self.client().batches.wait(BATCH_ID)["batch"]["status"], "failed")

    def test_wait_times_out(self) -> None:
        self.server.on("GET", f"/v1/batch/{BATCH_ID}", Resp(200, {"batch": {"id": BATCH_ID, "status": "processing"}, "items": []}))
        client = self.client()
        client._http.sleep = time.sleep
        with self.assertRaises(YouTubeTranscriptError) as cm:
            client.batches.wait(BATCH_ID, timeout=0.3, poll_interval=0.05)
        self.assertEqual(cm.exception.code, "TIMEOUT")

    def test_wait_survives_429(self) -> None:
        self.server.on(
            "GET",
            f"/v1/batch/{BATCH_ID}",
            err(429, "RATE_LIMITED", headers={"Retry-After": "4"}),
            Resp(200, {"batch": {"id": BATCH_ID, "status": "completed"}, "items": []}),
        )
        data = self.client(max_retries=0).batches.wait(BATCH_ID)
        self.assertEqual(data["batch"]["status"], "completed")
        self.assertIn(4.0, self.sleeps)

    def test_wait_raises_other_errors(self) -> None:
        self.server.on("GET", f"/v1/batch/{BATCH_ID}", err(404, "NO_TRANSCRIPT", "Batch not found"))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().batches.wait(BATCH_ID)
        self.assertEqual(cm.exception.status, 404)

    def test_export_returns_bytes(self) -> None:
        blob = b"PK\x03\x04\x00\xff\xfe binary"
        self.server.on("GET", f"/v1/batch/{BATCH_ID}/export", Resp(200, blob, {"Content-Type": "application/zip"}))
        data = self.client().batches.export(BATCH_ID, "zip", files="srt", timestamps=False)
        self.assertEqual(data, blob)
        self.assertIsInstance(data, bytes)
        self.assertEqual(self.server.requests[0].query, {"format": "zip", "files": "srt", "timestamps": "false"})

    def test_export_default_format(self) -> None:
        self.server.on("GET", f"/v1/batch/{BATCH_ID}/export", Resp(200, b"PK", {"Content-Type": "application/zip"}))
        self.client().batches.export(BATCH_ID)
        self.assertEqual(self.server.requests[0].query, {"format": "zip"})

    def test_delete(self) -> None:
        path = f"/v1/library/batches/{BATCH_ID}"
        self.server.on("DELETE", path, Resp(200, {"removed": True}))
        self.assertEqual(self.client().batches.delete(BATCH_ID), {"removed": True})


class AccountTests(Base):
    def test_usage(self) -> None:
        body = {
            "credits": {"balance": 10, "freeToday": {"limit": 3, "used": 0, "remaining": 3, "resetsAt": "x"}, "available": 13, "hasPurchased": True},
            "batch": {"itemsPerJob": 100},
            "limits": {"taskConcurrency": 2, "activeTasks": 0},
        }
        self.server.on("GET", "/v1/usage", Resp(200, body))
        self.assertEqual(self.client().account.usage(), body)

    def test_wrong_key_maps_to_invalid_api_key(self) -> None:
        self.server.on("GET", "/v1/usage", err(401, "INVALID_API_KEY", "Invalid API key", {"X-Request-Id": "r1"}))
        with self.assertRaises(YouTubeTranscriptError) as cm:
            self.client().account.usage()
        self.assertEqual((cm.exception.status, cm.exception.code, cm.exception.request_id), (401, "INVALID_API_KEY", "r1"))
        self.assertEqual(len(self.server.requests), 1)


if __name__ == "__main__":
    unittest.main()
