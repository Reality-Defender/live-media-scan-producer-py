"""Batch mode: stream every media file in a directory and write results to CSV."""
import asyncio
import csv
import dataclasses
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .main import (
    EXTENSION_MEDIA_TYPES,
    Config,
    config_from_args,
    current_file,
    fetch_session_results,
    run_session,
)

log = logging.getLogger(__name__)

CSV_FIELDS = [
    "filename",
    "media_type",
    "session_id",
    "stream_id",
    "conclusion",
    "probability",
    "reason",
    "inconclusive_code",
    "inconclusive_contributors",
    "ccf_runs",
    "languages",
    "milliseconds_to_conclusion",
    "created_at",
    "updated_at",
    "error",
]


def find_media_files(directory: Path) -> tuple[list[Path], list[Path]]:
    """Return (media files, skipped files) directly inside directory, sorted by name.

    A file counts as media if its extension is one the producer knows how to send.
    Hidden files are ignored and subdirectories are not searched.
    """
    media: list[Path] = []
    skipped: list[Path] = []
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        if entry.suffix.lower() in EXTENSION_MEDIA_TYPES:
            media.append(entry)
        else:
            skipped.append(entry)
    return media, skipped


def _format_languages(languages: Any) -> str:
    if not isinstance(languages, list):
        return ""
    parts = []
    for lang in languages:
        if not isinstance(lang, dict) or not lang.get("language"):
            continue
        name = str(lang["language"])
        if lang.get("supported") is False:
            name += "(unsupported)"
        parts.append(name)
    return ";".join(parts)


def _compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _contributors(inconclusive: dict) -> list[dict]:
    contributors = inconclusive.get("contributors")
    if not isinstance(contributors, list):
        return []
    return [c for c in contributors if isinstance(c, dict)]


def _ccf_found(runs: Any) -> bool:
    """True if any content filtering run classified the audio as prerecorded."""
    if not isinstance(runs, list):
        return False
    return any(isinstance(r, dict) and r.get("outcome") == "prerecorded_machine_response" for r in runs)


def _format_contributors(contributors: list[dict]) -> str:
    """Join contributors as code:source with ';', in API order (most frequent first).

    A pair is listed once even when the API has several contributors for it
    (e.g. low_quality_audio from both SKIP_LOW_QUALITY and SKIP_LOUDNESS).
    """
    pairs: list[str] = []
    for contributor in contributors:
        code = contributor.get("code")
        if not code:
            continue
        source = contributor.get("source")
        pair = f"{code}:{source}" if source else str(code)
        if pair not in pairs:
            pairs.append(pair)
    return ";".join(pairs)


def flatten_result(result: dict) -> dict[str, Any]:
    """Pick the CSV-friendly subset of one Session API stream result.

    The inconclusive_reason object is reduced to its code and its contributors as
    code:source pairs. When CCF (content filtering) found prerecorded audio in any
    run, whatever the conclusion, content_filtering_runs goes in ccf_runs as
    compact JSON. metadata is left out.
    """
    inconclusive = result.get("inconclusive_reason")
    if not isinstance(inconclusive, dict):
        inconclusive = {}
    contributors = _contributors(inconclusive)
    runs = result.get("content_filtering_runs")

    reason = result.get("reason")
    if reason is not None and not isinstance(reason, str):
        reason = str(reason)

    return {
        "session_id": result.get("session_id"),
        "stream_id": result.get("stream_id"),
        "conclusion": result.get("conclusion"),
        "probability": result.get("probability"),
        "reason": reason,
        "inconclusive_code": inconclusive.get("code"),
        "inconclusive_contributors": _format_contributors(contributors),
        "languages": _format_languages(result.get("languages")),
        "milliseconds_to_conclusion": result.get("milliseconds_to_conclusion"),
        "created_at": result.get("created_at"),
        "updated_at": result.get("updated_at"),
        "ccf_runs": _compact_json(runs) if _ccf_found(runs) else None,
    }


async def process_file(base_config: Config, file_path: Path, is_test_call: bool) -> dict[str, Any]:
    """Stream one file and fetch its results. Never raises: failures go in the 'error' column."""
    current_file.set(file_path.name)
    config = dataclasses.replace(base_config, file_path=str(file_path))
    session_id = str(uuid.uuid4())
    row: dict[str, Any] = {"filename": file_path.name, "session_id": session_id}

    try:
        row["media_type"] = config.resolve_media_type()
        await run_session(config, is_test_call, session_id=session_id)
    except Exception as e:
        log.error("Session failed: %s", e)
        row["error"] = str(e) or type(e).__name__
        return row

    if not config.enable_result_retrieval:
        return row

    try:
        results = await asyncio.to_thread(
            fetch_session_results, config.session_api_base_url, config.api_key, session_id,
        )
    except Exception as e:
        log.error("Failed to retrieve session results: %s", e)
        row["error"] = f"result retrieval failed: {e}"
        return row

    if not results:
        row["error"] = "no session results returned"
        log.warning("No session results returned")
        return row

    if len(results) > 1:
        log.warning("Session API returned %d results; using the first", len(results))
    row.update({k: v for k, v in flatten_result(results[0]).items() if v is not None})
    row["session_id"] = row.get("session_id") or session_id
    log.info("Result: conclusion=%s, probability=%s", row.get("conclusion"), row.get("probability"))
    return row


async def _run_all(
    base_config: Config,
    files: list[Path],
    is_test_call: bool,
    max_parallel: int,
    writer: csv.DictWriter,
    csv_file,
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(max_parallel)
    rows: list[dict[str, Any]] = []
    total = len(files)

    async def worker(path: Path) -> dict[str, Any]:
        async with semaphore:
            return await process_file(base_config, path, is_test_call)

    tasks = [asyncio.create_task(worker(f)) for f in files]
    for done, task in enumerate(asyncio.as_completed(tasks), start=1):
        row = await task
        rows.append(row)
        writer.writerow(row)
        csv_file.flush()
        status = f"ERROR: {row['error']}" if row.get("error") else f"{row.get('conclusion')} ({row.get('probability')})"
        log.info("[%d/%d] %s: %s", done, total, row["filename"], status)
    return rows


def run_batch(args) -> int:
    """Entry point for --dir. Returns the process exit code."""
    directory = Path(args.dir_path).expanduser()
    if not directory.is_dir():
        log.error("Directory not found: %s", directory)
        return 1

    files, skipped = find_media_files(directory)
    if skipped:
        log.info(
            "Skipping %d file(s) with unrecognized extensions: %s",
            len(skipped), ", ".join(p.name for p in skipped),
        )
    if not files:
        log.error("No media files found in %s", directory)
        return 1

    base_config = config_from_args(args)
    workers = min(args.max_parallel, len(files))
    log.info(
        "Found %d media file(s) in %s; running %d at a time [%s]",
        len(files), directory, workers, "TEST CALL" if args.test else "REAL CALL",
    )
    if not base_config.enable_result_retrieval:
        log.warning("ENABLE_RESULT_RETRIEVAL is off; the CSV will only contain file names and session IDs")

    started = time.monotonic()
    output = os.path.abspath(args.output_csv)
    with open(output, "w", newline="") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        csv_file.flush()
        rows = asyncio.run(_run_all(base_config, files, args.test, workers, writer, csv_file))

    errors = sum(1 for r in rows if r.get("error"))
    elapsed = int(time.monotonic() - started)
    log.info(
        "Done in %dm %ds: %d succeeded, %d failed. Results written to %s",
        elapsed // 60, elapsed % 60, len(rows) - errors, errors, output,
    )
    return 1 if errors else 0
