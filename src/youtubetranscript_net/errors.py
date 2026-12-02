"""The single error type raised by the SDK."""

from __future__ import annotations

from typing import Any, Dict, Optional


class YouTubeTranscriptError(Exception):
    """Raised for every failure: HTTP errors, network errors, timeouts, local validation.

    Attributes:
        status: HTTP status code; ``0`` for errors that did not come from an HTTP
            response (network error, timeout, local validation, failed job).
        code: The server's ``error.code`` (for example ``INVALID_VIDEO``). Other
            values: ``HTTP_<status>`` for a non-JSON error response,
            ``NETWORK_ERROR``, ``TIMEOUT``, ``API_KEY_REQUIRED``,
            ``INVALID_REQUEST``, ``INVALID_RESPONSE``, ``TRANSCRIPT_FAILED``.
        message: Human-readable message.
        request_id: The ``X-Request-Id`` response header, when present.
        retry_after: Seconds from the ``Retry-After`` header, when present.
        details: The server's ``error`` object as received (for example
            ``availableLanguages`` or ``creditsRequired``), or ``None``.
        job_id: The transcript job this error belongs to, when there is one.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        code: str = "UNKNOWN",
        request_id: Optional[str] = None,
        retry_after: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
        job_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id
        self.retry_after = retry_after
        self.details = details
        self.job_id = job_id

    @property
    def retryable(self) -> bool:
        """True for 429, 5xx and ``NETWORK_ERROR``."""
        return self.status == 429 or 500 <= self.status < 600 or self.code == "NETWORK_ERROR"

    def __str__(self) -> str:
        parts = [self.code]
        if self.status:
            parts.append(f"HTTP {self.status}")
        head = " ".join(parts)
        text = f"{head}: {self.message}"
        if self.request_id:
            text += f" (request id {self.request_id})"
        return text

    def __repr__(self) -> str:
        return (
            f"YouTubeTranscriptError(status={self.status!r}, code={self.code!r}, "
            f"message={self.message!r}, request_id={self.request_id!r})"
        )
