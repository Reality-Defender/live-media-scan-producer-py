import csv
import dataclasses
import json
import os
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from live_media_scan_producer import batch
from live_media_scan_producer.main import Config, SessionError

SAMPLE_RESULT = {
    "session_id": "sess-1",
    "stream_id": "stream-1",
    "call_id": "call-1",
    "conclusion": "INCONCLUSIVE",
    "probability": 0.42,
    "reason": None,
    "inconclusive_reason": {
        "code": "insufficient_speech",
        "primary_contributor": {"code": "insufficient_speech", "source": "aggregation", "count": 1},
        "contributors": [
            {"code": "silence", "source": "preprocessing", "preprocessing_conclusion": "SKIP_SILENCE", "count": 3},
            {"code": "insufficient_speech", "source": "aggregation", "count": 1},
            {"code": "low_quality_audio", "source": "preprocessing", "preprocessing_conclusion": "SKIP_LOUDNESS", "count": 1},
            {"code": "low_quality_audio", "source": "preprocessing", "preprocessing_conclusion": "SKIP_LOW_QUALITY", "count": 1},
        ],
        "total_segment_count": 10,
        "processed_segment_count": 1,
        "skipped_segment_count": 5,
        "unclassified_segment_count": 4,
    },
    "languages": [{"language": "en", "supported": True}, {"language": "xx", "supported": False}],
    "metadata": {"foo": "bar"},
    "content_filtering_runs": None,
    "milliseconds_to_conclusion": 8123,
    "created_at": "2026-12-16T10:00:00Z",
    "updated_at": "2026-12-16T10:00:09Z",
}


def make_config(**overrides) -> Config:
    config = Config(api_key="k", lms_endpoint="wss://dev.lms.example.com/ws", file_path="./audio.wav")
    return dataclasses.replace(config, **overrides)


class TestFindMediaFiles(unittest.TestCase):
    def test_filters_by_extension_and_skips_hidden_and_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ["b.mp3", "a.WAV", "notes.txt", ".hidden.wav", "c.ulaw"]:
                Path(d, name).write_bytes(b"x")
            os.mkdir(Path(d, "sub.wav"))

            media, skipped = batch.find_media_files(Path(d))

        self.assertEqual([p.name for p in media], ["a.WAV", "b.mp3", "c.ulaw"])
        self.assertEqual([p.name for p in skipped], ["notes.txt"])


class TestFlattenResult(unittest.TestCase):
    def test_flattens_nested_fields_and_drops_unsupported_ones(self):
        flat = batch.flatten_result(SAMPLE_RESULT)

        self.assertEqual(flat["conclusion"], "INCONCLUSIVE")
        self.assertEqual(flat["probability"], 0.42)
        self.assertEqual(flat["inconclusive_code"], "insufficient_speech")
        self.assertEqual(
            flat["inconclusive_contributors"],
            "silence:preprocessing;insufficient_speech:aggregation;low_quality_audio:preprocessing",
        )
        self.assertNotIn("total_segment_count", flat)
        self.assertEqual(flat["languages"], "en;xx(unsupported)")
        self.assertIsNone(flat["ccf_runs"])  # content_filtering_runs is null
        self.assertNotIn("metadata", flat)
        self.assertNotIn("call_id", flat)
        self.assertTrue(set(flat) <= set(batch.CSV_FIELDS))

    def test_handles_conclusive_result_without_inconclusive_reason(self):
        flat = batch.flatten_result({"conclusion": "AUTHENTIC", "probability": 0.01, "reason": "clean"})

        self.assertEqual(flat["reason"], "clean")
        self.assertIsNone(flat["inconclusive_code"])
        self.assertIsNone(flat["ccf_runs"])
        self.assertEqual(flat["inconclusive_contributors"], "")

    def test_ccf_found_includes_runs(self):
        reason = {
            "code": "recognized_system_voice",
            "primary_contributor": {"code": "recognized_system_voice", "source": "content_filtering", "count": 1},
            "contributors": [{"code": "recognized_system_voice", "source": "content_filtering", "count": 1}],
            "total_segment_count": 3,
            "processed_segment_count": 2,
            "skipped_segment_count": 1,
            "unclassified_segment_count": 0,
        }
        runs = [{
            "order": 1,
            "outcome": "prerecorded_machine_response",
            "category": "voicemail",
            "disposition": "final",
            "segment_ids": ["2z3ExBoJa3qlgCnjhxkD8kjyhXL"],
        }]
        flat = batch.flatten_result({
            "conclusion": "INCONCLUSIVE",
            "inconclusive_reason": reason,
            "content_filtering_runs": runs,
        })

        self.assertEqual(flat["inconclusive_contributors"], "recognized_system_voice:content_filtering")
        self.assertEqual(json.loads(flat["ccf_runs"]), runs)

    def test_ccf_runs_kept_when_conclusive(self):
        runs = [
            {"order": 1, "outcome": "prerecorded_machine_response", "category": "IVR",
             "disposition": "skipped", "segment_ids": ["a", "b"]},
            {"order": 2, "outcome": "non_prerecorded_machine_response", "category": None,
             "disposition": "final", "segment_ids": ["c"]},
        ]
        flat = batch.flatten_result({"conclusion": "ARTIFICIAL", "inconclusive_reason": None, "content_filtering_runs": runs})

        self.assertEqual(flat["inconclusive_contributors"], "")
        self.assertEqual(json.loads(flat["ccf_runs"]), runs)

    def test_preprocessing_voicemail_is_not_ccf(self):
        reason = {
            "code": "recognized_system_voice",
            "contributors": [{
                "code": "recognized_system_voice",
                "source": "preprocessing",
                "preprocessing_conclusion": "SKIP_VOICEMAIL",
                "count": 3,
            }],
        }
        runs = [{"order": 1, "outcome": "non_prerecorded_machine_response", "category": None,
                 "disposition": "final", "segment_ids": ["s1"]}]
        flat = batch.flatten_result({"conclusion": "INCONCLUSIVE", "inconclusive_reason": reason, "content_filtering_runs": runs})

        self.assertEqual(flat["inconclusive_code"], "recognized_system_voice")
        self.assertEqual(flat["inconclusive_contributors"], "recognized_system_voice:preprocessing")
        self.assertIsNone(flat["ccf_runs"])
        self.assertEqual(flat["languages"], "")


class TestProcessFile(unittest.IsolatedAsyncioTestCase):
    @patch("live_media_scan_producer.batch.fetch_session_results", return_value=[SAMPLE_RESULT])
    @patch("live_media_scan_producer.batch.run_session", new_callable=AsyncMock)
    async def test_success_row(self, mock_run, mock_fetch):
        row = await batch.process_file(make_config(), Path("/x/call.mp3"), True)

        config_used, is_test = mock_run.call_args.args
        self.assertEqual(config_used.file_path, "/x/call.mp3")
        self.assertTrue(is_test)
        self.assertEqual(mock_fetch.call_args.args[2], mock_run.call_args.kwargs["session_id"])
        self.assertEqual(row["filename"], "call.mp3")
        self.assertEqual(row["media_type"], "audio/mpeg")
        self.assertEqual(row["conclusion"], "INCONCLUSIVE")
        self.assertNotIn("error", row)

    @patch("live_media_scan_producer.batch.fetch_session_results")
    @patch("live_media_scan_producer.batch.run_session", new_callable=AsyncMock)
    async def test_session_error_recorded(self, mock_run, mock_fetch):
        mock_run.side_effect = SessionError("Server rejected the stream: code=BAD")

        row = await batch.process_file(make_config(), Path("/x/call.wav"), True)

        self.assertEqual(row["error"], "Server rejected the stream: code=BAD")
        self.assertTrue(row["session_id"])
        mock_fetch.assert_not_called()

    @patch("live_media_scan_producer.batch.run_session", new_callable=AsyncMock)
    async def test_lpcm_without_rate_fails_before_connecting(self, mock_run):
        row = await batch.process_file(make_config(), Path("/x/raw.pcm"), True)

        self.assertIn("requires rate=", row["error"])
        mock_run.assert_not_called()

    @patch("live_media_scan_producer.batch.fetch_session_results", return_value=[])
    @patch("live_media_scan_producer.batch.run_session", new_callable=AsyncMock)
    async def test_missing_results_recorded(self, mock_run, mock_fetch):
        row = await batch.process_file(make_config(), Path("/x/call.wav"), True)

        self.assertEqual(row["error"], "no session results returned")

    @patch("live_media_scan_producer.batch.fetch_session_results")
    @patch("live_media_scan_producer.batch.run_session", new_callable=AsyncMock)
    async def test_result_retrieval_disabled(self, mock_run, mock_fetch):
        row = await batch.process_file(make_config(enable_result_retrieval=False), Path("/x/call.wav"), True)

        mock_fetch.assert_not_called()
        self.assertNotIn("error", row)
        self.assertTrue(row["session_id"])


class TestRunBatch(unittest.TestCase):
    def _args(self, d, out, **overrides):
        values = dict(
            dir_path=d, output_csv=out, max_parallel=2, test=True,
            file_path=None, mime_type=None, rate=None, bitrate=None,
        )
        values.update(overrides)
        return Namespace(**values)

    @patch("live_media_scan_producer.batch.config_from_args", return_value=make_config())
    @patch("live_media_scan_producer.batch.process_file", new_callable=AsyncMock)
    def test_writes_one_row_per_file(self, mock_process, mock_config):
        async def fake(cfg, path, is_test):
            if path.name == "bad.wav":
                return {"filename": path.name, "session_id": "s-bad", "error": "boom"}
            return {"filename": path.name, "session_id": f"s-{path.stem}", "conclusion": "AUTHENTIC"}
        mock_process.side_effect = fake

        with tempfile.TemporaryDirectory() as d:
            for name in ["a.wav", "bad.wav", "c.mp3", "readme.txt"]:
                Path(d, name).write_bytes(b"x")
            out = os.path.join(d, "out.csv")

            code = batch.run_batch(self._args(d, out))

            with open(out, newline="") as f:
                reader = csv.DictReader(f)
                self.assertEqual(reader.fieldnames, batch.CSV_FIELDS)
                rows = sorted(reader, key=lambda r: r["filename"])

        self.assertEqual(code, 1)
        self.assertEqual([r["filename"] for r in rows], ["a.wav", "bad.wav", "c.mp3"])
        self.assertEqual(rows[0]["conclusion"], "AUTHENTIC")
        self.assertEqual(rows[1]["error"], "boom")

    def test_missing_directory(self):
        self.assertEqual(batch.run_batch(self._args("/nonexistent/dir", "out.csv")), 1)

    @patch("live_media_scan_producer.batch.config_from_args", return_value=make_config())
    def test_empty_directory(self, mock_config):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "notes.txt").write_bytes(b"x")
            self.assertEqual(batch.run_batch(self._args(d, os.path.join(d, "o.csv"))), 1)
