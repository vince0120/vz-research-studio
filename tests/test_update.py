"""Reproduce the Pages refdata outage without any downloads or production files."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import sys

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import update


ITEM = ("refdata", "https://example.invalid/metadata.js")
ROW = {"id": "demo", "venue": "iclr", "title": "Example", "image": "images/iclr/final/a.jpg",
       "year": 2026, "authors": ["Example"], "paper": "demo", "pdf_source": "demo"}
GOOD = b"window.DATA=" + json.dumps([ROW] * 1001).encode() + b";"


def response(status=200, data=GOOD, headers=None):
    r = requests.Response()
    r.status_code = status
    r.url = ITEM[1]
    r.headers.update(headers or {})
    r._content = data
    r._content_consumed = True
    return r


class GalleryRefreshTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "http").mkdir()
        self.cache = root / "refdata"
        self.tmp = root / "refdata.download"
        self.enterContext(patch.object(update, "WORK", root))
        self.get = self.enterContext(patch("requests.get"))
        self.sleep = self.enterContext(patch("update.time.sleep"))
        self.out = self.enterContext(redirect_stdout(StringIO()))

    def test_connection_failure_then_fresh_valid_data(self):
        self.get.side_effect = [requests.ConnectionError("offline"), response()]
        self.assertEqual(update.refresh(ITEM), "received")
        self.assertEqual(self.cache.read_bytes(), GOOD)
        self.sleep.assert_called_once_with(2)
        update.require_gallery()

    def test_interrupted_download_never_clobbers_existing_data(self):
        self.cache.write_bytes(GOOD)

        def broken_parts(*_):
            yield b"window.DATA=["
            raise requests.exceptions.ChunkedEncodingError("reset")

        def broken_response(*args, **kwargs):
            r = response()
            r.iter_content = broken_parts
            return r
        self.get.side_effect = broken_response
        self.assertEqual(update.refresh(ITEM), "failed")
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [2, 4])
        self.assertFalse(self.tmp.exists())
        self.assertEqual(self.cache.read_bytes(), GOOD)
        update.require_gallery()

    def test_bad_response_cannot_replace_good_snapshot(self):
        self.cache.write_bytes(GOOD)
        self.get.return_value = response(data=b"invalid=1;")
        self.assertEqual(update.refresh(ITEM), "failed")
        self.get.assert_called_once()
        self.assertFalse(self.tmp.exists())
        self.assertEqual(self.cache.read_bytes(), GOOD)

    def test_empty_runner_does_not_publish_after_exhausting_retries(self):
        self.get.side_effect = requests.Timeout("offline")
        self.assertEqual(update.refresh(ITEM), "failed")
        self.assertEqual(self.get.call_count, 3)
        with self.assertRaisesRegex(RuntimeError, "refdata"):
            update.require_gallery()

    def test_invalid_or_truncated_restored_files_are_rejected(self):
        for content in [b"not-js", GOOD[:55], b"data=[]", b"data=" + json.dumps([{"image": "x"}] * 1001).encode()]:
            self.cache.write_bytes(content)
            with self.assertRaisesRegex(RuntimeError, "refdata"):
                update.require_gallery()

    def test_backoff_honours_retry_after_and_permanent_http_errors(self):
        self.get.side_effect = [response(429, headers={"Retry-After": "9"}), response(503), response()]
        self.assertEqual(update.refresh(ITEM), "received")
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [9, 4])
        for status, headers in [(429, {"Retry-After": "300"}), (404, {}), (403, {})]:
            self.get.reset_mock()
            self.get.side_effect = [response(status, headers=headers)]
            self.assertEqual(update.refresh(ITEM), "failed")
            self.get.assert_called_once()
        update.require_gallery()

    def test_corrupted_cache_is_not_trusted_on_304(self):
        self.cache.write_bytes(b"corrupt")
        self.get.return_value = response(304)
        self.assertEqual(update.refresh(ITEM), "unchanged")
        with self.assertRaisesRegex(RuntimeError, "refdata"):
            update.require_gallery()

    def test_sync_uses_verified_cache_and_emits_a_warning(self):
        self.cache.write_bytes(GOOD)
        self.get.side_effect = requests.ConnectionError("offline")
        sources = [ITEM, ("other", "https://example.invalid/other")]
        def refresh(item):
            return actual(item) if item == ITEM else "received"
        actual = update.refresh
        with patch.dict(sys.modules, {"iclr27": Mock(), "multimedia": Mock()}), \
             patch.object(update, "feeds", return_value=sources), \
             patch.object(update, "refresh", side_effect=refresh), \
             patch.object(update.subprocess, "run"), patch.dict(update.os.environ, {"GITHUB_ACTIONS":"true"}):
            update.write(update.WORK / "openalex.json", {})
            update.sync(True)
        self.assertIn("::warning::", self.out.getvalue())
        self.assertEqual(self.cache.read_bytes(), GOOD)

    def test_all_sources_down_is_still_fatal_even_with_cache(self):
        self.cache.write_bytes(GOOD)
        with patch.dict(sys.modules, {"iclr27": Mock(), "multimedia": Mock()}), \
             patch.object(update, "feeds", return_value=[ITEM]), \
             patch.object(update, "refresh", return_value="failed"), \
             self.assertRaisesRegex(RuntimeError, "全部数据源"):
            update.sync(True)


if __name__ == "__main__":
    unittest.main()
