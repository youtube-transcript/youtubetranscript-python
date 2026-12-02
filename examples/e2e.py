"""End-to-end check against a running API (SPEC.md section 5).

    YTT_API_KEY=ytt_... PYTHONPATH=src python3 examples/e2e.py
"""

import os
import sys
from typing import Callable, Optional

from youtubetranscript_net import YouTubeTranscript, YouTubeTranscriptError

VIDEO_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def expect_error(code: str, status: Optional[int], call: Callable[[], object]) -> YouTubeTranscriptError:
    try:
        call()
    except YouTubeTranscriptError as error:
        check(error.code == code, f"expected code {code}, got {error.code}")
        if status is not None:
            check(error.status == status, f"expected status {status}, got {error.status}")
        return error
    raise AssertionError(f"expected {code}, got no error")


def main() -> None:
    client = YouTubeTranscript()

    def usage() -> None:
        check(isinstance(client.account.usage()["credits"]["available"], (int, float)), "credits.available")

    def info() -> None:
        check(bool(client.transcripts.info(VIDEO_URL).get("title")), "title")

    def get_json() -> None:
        result = client.transcripts.get("jNQXAC9IVRw")
        check(result.status == "success", "status")
        check(result.transcript is not None and len(result.transcript.segments) > 0, "segments")
        check(result.transcript.segments[0].start is not None, "start")

    def get_text() -> None:
        check(bool(client.transcripts.get("https://youtu.be/jNQXAC9IVRw", format="text").text), "text")

    def download() -> None:
        check("-->" in client.transcripts.download("jNQXAC9IVRw", "srt"), "srt")
        check(client.transcripts.download("jNQXAC9IVRw", "vtt").startswith("WEBVTT"), "vtt")

    def listing() -> None:
        page = client.transcripts.list(page_size=5)
        check(isinstance(page["transcripts"], list) and page["total"] >= 1, "list")

    def batch() -> None:
        created = client.batches.create(items=[VIDEO_URL, "https://youtu.be/9bZkp7q19f0"])
        done = client.batches.wait(created["id"], poll_interval=2)
        check(done["batch"]["status"] == "completed", f"status {done['batch']['status']}")
        check(client.batches.export(created["id"]).startswith(b"PK"), "zip")
        check(client.batches.delete(created["id"]).get("removed") is True, "delete")

    def errors() -> None:
        err = expect_error(
            "INVALID_VIDEO", 400, lambda: client.transcripts.get("https://www.youtube.com/watch?v=xxxxxxxxxxx")
        )
        check(bool(err.request_id), "request_id")
        bad = YouTubeTranscript(api_key="ytt_" + "A" * 43)
        expect_error("INVALID_API_KEY", 401, bad.account.usage)

    def missing_key() -> None:
        saved = os.environ.pop("YTT_API_KEY", None)
        try:
            expect_error("API_KEY_REQUIRED", 0, YouTubeTranscript)
        finally:
            if saved is not None:
                os.environ["YTT_API_KEY"] = saved

    steps = [
        ("usage", usage),
        ("info", info),
        ("get json", get_json),
        ("get text", get_text),
        ("download srt/vtt", download),
        ("list", listing),
        ("batch create/wait/export/delete", batch),
        ("errors", errors),
        ("missing key", missing_key),
    ]
    for name, step in steps:
        try:
            step()
        except Exception as error:  # noqa: BLE001 - report any failure and stop
            print(f"FAIL {name}: {type(error).__name__}: {error}", file=sys.stderr)
            sys.exit(1)
        print(f"ok {name}")


if __name__ == "__main__":
    main()
