"""Typed views over the API's JSON.

Unknown fields are ignored; every object keeps the original JSON in ``raw``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def _opt_str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _opt_num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _opt_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


@dataclass
class Segment:
    """One caption line. ``start`` and ``duration`` are seconds, ``None`` when the
    request used ``include_timestamp=False``."""

    text: str
    start: Optional[float] = None
    duration: Optional[float] = None


@dataclass
class Transcript:
    """A transcript with its segments (``format="json"``)."""

    platform: str
    external_id: str
    lang: str
    segments: List[Segment]
    origin: Optional[str] = None
    title: Optional[str] = None
    channel: Optional[str] = None
    duration_sec: Optional[int] = None
    id: Optional[str] = None
    source_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    published_at: Optional[str] = None
    created_at: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> "Transcript":
        segments = []
        for item in data.get("segments") or []:
            if not isinstance(item, dict):
                continue
            segments.append(
                Segment(
                    text=str(item.get("text", "")),
                    start=_opt_num(item.get("start")),
                    duration=_opt_num(item.get("duration")),
                )
            )
        return cls(
            platform=str(data.get("platform", "")),
            external_id=str(data.get("externalId", "")),
            lang=str(data.get("lang", "")),
            segments=segments,
            origin=_opt_str(data.get("origin")),
            title=_opt_str(data.get("title")),
            channel=_opt_str(data.get("channel")),
            duration_sec=_opt_int(data.get("durationSec")),
            id=_opt_str(data.get("id")),
            source_url=_opt_str(data.get("sourceUrl")),
            thumbnail_url=_opt_str(data.get("thumbnailUrl")),
            published_at=_opt_str(data.get("publishedAt")),
            created_at=_opt_str(data.get("createdAt")),
            raw=data,
        )


@dataclass
class TranscriptResult:
    """A finished transcript. ``format="json"`` fills ``transcript``;
    ``format="text"`` fills ``text``."""

    status: str
    language: str
    format: str
    job_id: Optional[str] = None
    cached: Optional[bool] = None
    length_seconds: Optional[int] = None
    length_text: Optional[str] = None
    metadata_status: Optional[str] = None
    transcript: Optional[Transcript] = None
    text: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> "TranscriptResult":
        transcript = data.get("transcript")
        metadata = data.get("metadata")
        cached = data.get("cached")
        return cls(
            status=str(data.get("status", "")),
            language=str(data.get("language", "")),
            format=str(data.get("format", "")),
            job_id=_opt_str(data.get("jobId")),
            cached=cached if isinstance(cached, bool) else None,
            length_seconds=_opt_int(data.get("lengthSeconds")),
            length_text=_opt_str(data.get("lengthText")),
            metadata_status=_opt_str(data.get("metadataStatus")),
            transcript=Transcript.from_json(transcript) if isinstance(transcript, dict) else None,
            text=_opt_str(data.get("text")),
            metadata=metadata if isinstance(metadata, dict) else None,
            raw=data,
        )


@dataclass
class TranscriptJob:
    """A transcript still being made (``status`` is ``pending``, ``processing``
    or ``failed``). Poll it with ``transcripts.job(job_id)``."""

    status: str
    job_id: str
    stage: Optional[str] = None
    error: Optional[Dict[str, Any]] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> "TranscriptJob":
        error = data.get("error")
        return cls(
            status=str(data.get("status", "")),
            job_id=str(data.get("jobId", "")),
            stage=_opt_str(data.get("stage")),
            error=error if isinstance(error, dict) else None,
            raw=data,
        )
