"""HTTP client for the YouTubeTranscript.net API (standard library only)."""

from __future__ import annotations

import email.utils
import http.client
import json
import os
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from .errors import YouTubeTranscriptError
from .models import TranscriptJob, TranscriptResult

__version__ = "0.1.1"

DEFAULT_BASE_URL = "https://api.youtubetranscript.net"
USER_AGENT = f"youtubetranscript-net-python/{__version__}"

_MAX_RETRY_AFTER = 60.0
_BACKOFF_BASE = 0.5
_BACKOFF_JITTER = 0.25
_DEFAULT_WAIT_MS = 10_000

JSON = Dict[str, Any]
Query = Mapping[str, Any]


class _Response(NamedTuple):
    status: int
    headers: Any
    body: bytes


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Seconds from a ``Retry-After`` header (delta-seconds or HTTP date)."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            return None
        seconds = when.timestamp() - time.time()
    return max(0.0, seconds)


def _query_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _is_timeout(error: BaseException) -> bool:
    return isinstance(error, (socket.timeout, TimeoutError))


class _Http:
    """One request pipeline: headers, error mapping and the retry loop."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        timeout: float,
        max_retries: int,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        # Replaceable in tests so that waits are instant and recordable.
        self.sleep: Callable[[float], None] = time.sleep
        self.jitter: Callable[[], float] = lambda: random.random() * _BACKOFF_JITTER

    # -- public ----------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Query] = None,
        body: Optional[JSON] = None,
        headers: Optional[Mapping[str, str]] = None,
        retry: bool = False,
    ) -> _Response:
        """Send a request. ``retry`` enables the automatic retry loop; callers
        only pass ``True`` for requests that are safe to repeat."""
        attempt = 0
        while True:
            try:
                return self._send_once(method, path, query, body, headers)
            except YouTubeTranscriptError as error:
                if not retry or not error.retryable or attempt >= self.max_retries:
                    raise
                self.sleep(self._delay(attempt, error.retry_after))
                attempt += 1

    def request_json(self, method: str, path: str, **kwargs: Any) -> JSON:
        response = self.request(method, path, **kwargs)
        try:
            data = json.loads(response.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            data = None
        if not isinstance(data, dict):
            raise YouTubeTranscriptError(
                "The server answered with a body that is not a JSON object.",
                status=response.status,
                code="INVALID_RESPONSE",
                request_id=response.headers.get("X-Request-Id"),
            )
        return data

    # -- internals -------------------------------------------------------

    def _delay(self, attempt: int, retry_after: Optional[float]) -> float:
        if retry_after is not None:
            return min(max(retry_after, 0.0), _MAX_RETRY_AFTER)
        return _BACKOFF_BASE * (2**attempt) + self.jitter()

    def _url(self, path: str, query: Optional[Query]) -> str:
        url = self.base_url + path
        if query:
            pairs: List[Tuple[str, str]] = [
                (key, _query_value(value)) for key, value in query.items() if value is not None
            ]
            if pairs:
                url += "?" + urllib.parse.urlencode(pairs)
        return url

    def _send_once(
        self,
        method: str,
        path: str,
        query: Optional[Query],
        body: Optional[JSON],
        extra_headers: Optional[Mapping[str, str]],
    ) -> _Response:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        data: Optional[bytes] = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(
            self._url(path, query), data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = response.read()
                return _Response(response.status, response.headers, payload)
        except urllib.error.HTTPError as error:
            try:
                payload = error.read()
            except (OSError, http.client.HTTPException) as read_error:
                raise self._transport_error(read_error) from read_error
            finally:
                error.close()
            raise self._http_error(error.code, error.headers, payload) from None
        except urllib.error.URLError as error:
            reason = error.reason if isinstance(error.reason, BaseException) else error
            raise self._transport_error(reason) from error
        except (OSError, http.client.HTTPException) as error:
            raise self._transport_error(error) from error

    def _transport_error(self, error: BaseException) -> YouTubeTranscriptError:
        if _is_timeout(error):
            return YouTubeTranscriptError(
                f"The request timed out after {self.timeout:g} seconds.",
                code="TIMEOUT",
            )
        return YouTubeTranscriptError(
            f"Could not reach the server: {error}",
            code="NETWORK_ERROR",
        )

    def _http_error(self, status: int, headers: Any, payload: bytes) -> YouTubeTranscriptError:
        request_id = headers.get("X-Request-Id")
        retry_after = _parse_retry_after(headers.get("Retry-After"))
        try:
            parsed = json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            message = error.get("message")
            return YouTubeTranscriptError(
                message if isinstance(message, str) and message else f"HTTP {status}",
                status=status,
                code=error["code"],
                request_id=request_id,
                retry_after=retry_after,
                details=error,
            )
        text = payload.decode("utf-8", errors="replace").strip()
        return YouTubeTranscriptError(
            text[:200] if text else f"HTTP {status}",
            status=status,
            code=f"HTTP_{status}",
            request_id=request_id,
            retry_after=retry_after,
        )


def _drop_none(values: Mapping[str, Any]) -> JSON:
    return {key: value for key, value in values.items() if value is not None}


def _id_path(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


class _Resource:
    def __init__(self, http_client: _Http) -> None:
        self._http = http_client


class Transcripts(_Resource):
    """Transcripts and the transcript library."""

    # -- extraction ------------------------------------------------------

    def _post(
        self,
        video: str,
        *,
        language: Optional[str],
        format: Optional[str],
        include_timestamp: Optional[bool],
        send_metadata: Optional[bool],
        confirm_credits: Optional[bool],
        wait_ms: Optional[int],
    ) -> JSON:
        body = _drop_none(
            {
                "url": video,
                "waitMs": wait_ms,
                "language": language,
                "format": format,
                "includeTimestamp": include_timestamp,
                "sendMetadata": send_metadata,
                "confirmCredits": confirm_credits,
            }
        )
        # One key per call; every automatic retry of this call resends the same
        # key, so the server never starts (or charges) a second task.
        key = str(uuid.uuid4())
        return self._http.request_json(
            "POST",
            "/v1/transcript",
            body=body,
            headers={"Idempotency-Key": key},
            retry=True,
        )

    def get(
        self,
        video: str,
        language: Optional[str] = None,
        format: Optional[str] = None,
        include_timestamp: Optional[bool] = None,
        send_metadata: Optional[bool] = None,
        confirm_credits: Optional[bool] = None,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
    ) -> TranscriptResult:
        """Get a transcript, waiting for it when it is not ready at once.

        ``video`` is a watch / youtu.be / Shorts link or an 11-character video id.
        Raises ``YouTubeTranscriptError`` with code ``TIMEOUT`` (and ``job_id``)
        when the transcript is not ready after ``timeout`` seconds.
        """
        deadline = time.monotonic() + timeout
        data = self._post(
            video,
            language=language,
            format=format,
            include_timestamp=include_timestamp,
            send_metadata=send_metadata,
            confirm_credits=confirm_credits,
            wait_ms=_DEFAULT_WAIT_MS,
        )
        status = data.get("status")
        if status == "success":
            return TranscriptResult.from_json(data)
        self._raise_if_failed(data)
        job_id = data.get("jobId")
        if status in ("pending", "processing") and isinstance(job_id, str) and job_id:
            return self._wait_for_job(job_id, deadline, poll_interval)
        raise YouTubeTranscriptError(
            "The server answered with an unexpected transcript response.",
            code="INVALID_RESPONSE",
        )

    def submit(
        self,
        video: str,
        language: Optional[str] = None,
        format: Optional[str] = None,
        include_timestamp: Optional[bool] = None,
        send_metadata: Optional[bool] = None,
        confirm_credits: Optional[bool] = None,
        wait_ms: Optional[int] = None,
    ) -> Union[TranscriptResult, TranscriptJob]:
        """Send the request once and return the first answer as is: a
        ``TranscriptResult`` when it is ready, otherwise a ``TranscriptJob``
        to poll with ``job()``. ``wait_ms`` (0-10000) is how long the server
        may hold the request for a fast result."""
        data = self._post(
            video,
            language=language,
            format=format,
            include_timestamp=include_timestamp,
            send_metadata=send_metadata,
            confirm_credits=confirm_credits,
            wait_ms=wait_ms,
        )
        return self._view(data)

    def job(self, job_id: str) -> Union[TranscriptResult, TranscriptJob]:
        """Read a job once: a ``TranscriptResult`` when finished, else a ``TranscriptJob``."""
        return self._view(self._job_json(job_id))

    def info(self, video: str) -> JSON:
        """Video details and caption languages (free)."""
        return self._http.request_json(
            "GET", "/v1/transcript/info", query={"url": video}, retry=True
        )

    # -- library ---------------------------------------------------------

    def list(
        self,
        q: Optional[str] = None,
        lang: Optional[str] = None,
        sort: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> JSON:
        """One page of your library: ``{transcripts, total, page, pageSize, langs}``."""
        return self._http.request_json(
            "GET",
            "/v1/library/transcripts",
            query={"q": q, "lang": lang, "sort": sort, "page": page, "pageSize": page_size},
            retry=True,
        )

    def download(
        self,
        video_id: str,
        format: str = "txt",
        language: Optional[str] = None,
    ) -> str:
        """A saved transcript as text. ``format`` is txt, srt, vtt, json or md."""
        response = self._http.request(
            "GET",
            f"/v1/library/transcripts/youtube/{_id_path(video_id)}/download",
            query={"format": format, "language": language},
            retry=True,
        )
        return response.body.decode("utf-8")

    def delete(self, video_id: str, language: Optional[str] = None) -> JSON:
        """Remove a transcript from your library: ``{"removed": True}``."""
        return self._http.request_json(
            "DELETE",
            f"/v1/library/transcripts/youtube/{_id_path(video_id)}",
            query={"language": language},
            retry=True,
        )

    # -- internals -------------------------------------------------------

    def _job_json(self, job_id: str) -> JSON:
        return self._http.request_json(
            "GET", f"/v1/transcript/job/{_id_path(job_id)}", retry=True
        )

    @staticmethod
    def _view(data: JSON) -> Union[TranscriptResult, TranscriptJob]:
        if data.get("status") == "success":
            return TranscriptResult.from_json(data)
        return TranscriptJob.from_json(data)

    @staticmethod
    def _raise_if_failed(data: JSON) -> None:
        if data.get("status") != "failed":
            return
        error = data.get("error")
        details = error if isinstance(error, dict) else None
        code = details.get("code") if details else None
        message = details.get("message") if details else None
        job_id = data.get("jobId")
        raise YouTubeTranscriptError(
            message if isinstance(message, str) and message else "The transcript job failed.",
            code=code if isinstance(code, str) and code else "TRANSCRIPT_FAILED",
            details=details,
            job_id=job_id if isinstance(job_id, str) else None,
        )

    def _wait_for_job(
        self, job_id: str, deadline: float, poll_interval: float
    ) -> TranscriptResult:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self._timeout(job_id)
            self._http.sleep(min(poll_interval, remaining))
            try:
                data = self._job_json(job_id)
            except YouTubeTranscriptError as error:
                if error.status != 429:
                    raise
                # Rate limited while polling is not a failure: wait as told, go on.
                wait = error.retry_after if error.retry_after is not None else poll_interval
                remaining = deadline - time.monotonic()
                self._http.sleep(max(0.0, min(wait, _MAX_RETRY_AFTER, remaining)))
                continue
            if data.get("status") == "success":
                return TranscriptResult.from_json(data)
            self._raise_if_failed(data)

    @staticmethod
    def _timeout(job_id: str) -> YouTubeTranscriptError:
        return YouTubeTranscriptError(
            "The transcript was not ready before the timeout. "
            "The job keeps running; read it later with transcripts.job().",
            code="TIMEOUT",
            job_id=job_id,
        )


class Batches(_Resource):
    """Transcribe many videos, a playlist or a channel."""

    def create(
        self,
        items: Optional[Sequence[str]] = None,
        playlist: Optional[str] = None,
        channel: Optional[str] = None,
        language: Optional[str] = None,
        limit: Optional[int] = None,
        name: Optional[str] = None,
    ) -> JSON:
        """Create a batch from exactly one of ``items`` (links or ids),
        ``playlist`` or ``channel``. Returns the batch object.

        Not retried automatically: repeating a create would charge twice.
        """
        given = [
            label
            for label, value in (("items", items), ("playlist", playlist), ("channel", channel))
            if value
        ]
        if len(given) != 1:
            raise YouTubeTranscriptError(
                "Pass exactly one of items, playlist or channel.",
                code="INVALID_REQUEST",
            )
        body: JSON = {}
        if items:
            if isinstance(items, str):
                raise YouTubeTranscriptError(
                    "items must be a list of links, not a single string.",
                    code="INVALID_REQUEST",
                )
            body["items"] = [{"url": url} for url in items]
        if playlist:
            body["playlist"] = playlist
        if channel:
            body["channel"] = channel
        body.update(_drop_none({"language": language, "limit": limit, "name": name}))
        data = self._http.request_json("POST", "/v1/batch", body=body, retry=False)
        batch = data.get("batch")
        if not isinstance(batch, dict):
            raise YouTubeTranscriptError(
                "The server answered without a batch.", code="INVALID_RESPONSE"
            )
        return batch

    def get(
        self,
        batch_id: str,
        max_results: Optional[int] = None,
        page_token: Optional[str] = None,
    ) -> JSON:
        """A batch with one page of its videos: ``{batch, items, nextPageToken?}``."""
        return self._http.request_json(
            "GET",
            f"/v1/batch/{_id_path(batch_id)}",
            query={"maxResults": max_results, "pageToken": page_token},
            retry=True,
        )

    def wait(
        self,
        batch_id: str,
        timeout: float = 1800.0,
        poll_interval: float = 3.0,
    ) -> JSON:
        """Poll until the batch is ``completed`` or ``failed`` and return the last
        ``get()`` result. Raises ``TIMEOUT`` after ``timeout`` seconds."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                data = self.get(batch_id)
            except YouTubeTranscriptError as error:
                if error.status != 429:
                    raise
                wait = error.retry_after if error.retry_after is not None else poll_interval
                remaining = deadline - time.monotonic()
                self._http.sleep(max(0.0, min(wait, _MAX_RETRY_AFTER, remaining)))
            else:
                batch = data.get("batch")
                status = batch.get("status") if isinstance(batch, dict) else None
                if status in ("completed", "failed"):
                    return data
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise YouTubeTranscriptError(
                    "The batch did not finish before the timeout.",
                    code="TIMEOUT",
                    details={"batchId": batch_id},
                )
            self._http.sleep(min(poll_interval, remaining))

    def export(
        self,
        batch_id: str,
        format: str = "zip",
        files: Optional[str] = None,
        timestamps: Optional[bool] = None,
    ) -> bytes:
        """Download a batch. ``format`` is zip, csv, txt, json, srt or vtt; ``files``
        (zip only) is the format of each file. Returns the file's bytes."""
        response = self._http.request(
            "GET",
            f"/v1/batch/{_id_path(batch_id)}/export",
            query={"format": format, "files": files, "timestamps": timestamps},
            retry=True,
        )
        return response.body

    def retry(self, batch_id: str) -> JSON:
        """Retry a finished batch's failed videos: ``{batch, retried, credits}``.

        Not retried automatically: repeating it would charge twice."""
        return self._http.request_json(
            "POST", f"/v1/batch/{_id_path(batch_id)}/retry", retry=False
        )

    def delete(self, batch_id: str) -> JSON:
        """Delete a batch: ``{"removed": True}``."""
        return self._http.request_json(
            "DELETE", f"/v1/library/batches/{_id_path(batch_id)}", retry=True
        )


class Account(_Resource):
    """Your credits and limits."""

    def usage(self) -> JSON:
        """``{credits{balance, freeToday{...}, available, hasPurchased}, batch{itemsPerJob}, limits{...}}``."""
        return self._http.request_json("GET", "/v1/usage", retry=True)


class YouTubeTranscript:
    """Client for the YouTubeTranscript.net API.

    Args:
        api_key: A ``ytt_...`` key. Defaults to the ``YTT_API_KEY`` environment variable.
        base_url: Defaults to ``YTT_BASE_URL``, then ``https://api.youtubetranscript.net``.
        timeout: Seconds for one HTTP request (default 60).
        max_retries: Automatic retries for safe requests (default 2).

    Raises:
        YouTubeTranscriptError: ``API_KEY_REQUIRED`` when no key is available.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 60.0,
        max_retries: int = 2,
    ) -> None:
        key = api_key or os.environ.get("YTT_API_KEY")
        if not key:
            raise YouTubeTranscriptError(
                "No API key. Pass api_key or set the YTT_API_KEY environment variable.",
                code="API_KEY_REQUIRED",
            )
        url = base_url or os.environ.get("YTT_BASE_URL") or DEFAULT_BASE_URL
        self._http = _Http(key, url.rstrip("/"), timeout, max_retries)
        self.transcripts = Transcripts(self._http)
        self.batches = Batches(self._http)
        self.account = Account(self._http)

    @property
    def base_url(self) -> str:
        return self._http.base_url
