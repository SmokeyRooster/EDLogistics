import io
import json
import os
import tempfile
import unittest
import urllib.error
import zipfile
from unittest.mock import patch

import group_op_sync as gos
import heartbeat_sync as hs
import updater


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if str(k).lower() == str(key).lower():
                return v
        return default


class _FakeResponse:
    def __init__(self, payload, headers=None, status=200):
        self._data = json.dumps(payload).encode("utf-8")
        self.headers = _FakeHeaders(headers or {})
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestAtlasModules(unittest.TestCase):
    def test_heartbeat_429_clamps_retry_after_and_401_stops(self):
        eng = hs.HeartbeatEngine(
            app_version="2.5.1",
            get_api_key=lambda: "atlas-key",
            is_enabled=lambda: True,
        )
        err_429 = urllib.error.HTTPError(
            hs.HEARTBEAT_URL,
            429,
            "Too Many Requests",
            _FakeHeaders({"Retry-After": "99999"}),
            io.BytesIO(b""),
        )
        with patch("urllib.request.urlopen", side_effect=err_429):
            wait = eng._post(eng.build_payload("running"), "atlas-key")
        self.assertEqual(wait, hs.MAX_BACKOFF_S)

        err_401 = urllib.error.HTTPError(
            hs.HEARTBEAT_URL,
            401,
            "Unauthorized",
            _FakeHeaders({}),
            io.BytesIO(b""),
        )
        with patch("urllib.request.urlopen", side_effect=err_401):
            wait_auth = eng._post(eng.build_payload("running"), "atlas-key")
        self.assertEqual(wait_auth, 0.0)
        self.assertTrue(eng._auth_failed)

    def test_group_op_parse_retry_after_rejects_inf_and_nan(self):
        self.assertIsNone(gos.GroupOpSyncEngine._parse_retry_after("inf"))
        self.assertIsNone(gos.GroupOpSyncEngine._parse_retry_after("nan"))
        self.assertEqual(gos.GroupOpSyncEngine._parse_retry_after("12"), 12.0)
        self.assertEqual(
            gos.GroupOpSyncEngine._parse_retry_after("99999"),
            gos.GroupOpSyncEngine.MAX_RETRY_AFTER_S,
        )

    def test_updater_version_comparison_and_check(self):
        self.assertTrue(updater.is_newer_version("v2.5.2", "2.5.1"))
        self.assertTrue(updater.is_newer_version("2.6", "2.5.1"))
        self.assertFalse(updater.is_newer_version("2.5.1", "2.5.1"))
        self.assertFalse(updater.is_newer_version("2.4.9", "2.5.1"))

        release_json = {
            "tag_name": "v2.6.0",
            "name": "EDLogistics v2.6.0",
            "body": "Auto-update support",
            "html_url": "https://github.com/example/EDLogistics/releases/tag/v2.6.0",
            "assets": [
                {
                    "name": "EDLogistics-v2.6.0.zip",
                    "browser_download_url": "https://github.com/example/EDLogistics/releases/download/v2.6.0/EDLogistics-v2.6.0.zip",
                    "size": 123456,
                }
            ],
        }
        with patch("urllib.request.urlopen", return_value=_FakeResponse(release_json)):
            res = updater.check_for_updates("2.5.1", repo="example/EDLogistics", skipped_version="2.5.2")
        self.assertTrue(res["ok"])
        self.assertTrue(res["update_available"])
        self.assertFalse(res["skipped"])
        self.assertEqual(res["asset_name"], "EDLogistics-v2.6.0.zip")

    def test_updater_stages_zip_and_blocks_zip_slip(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_zip = os.path.join(tmp, "bad.zip")
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../evil.txt", "nope")

            class _ZipResp:
                def __init__(self, path):
                    self._f = open(path, "rb")

                def read(self, n=-1):
                    return self._f.read(n)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self._f.close()

            with patch("urllib.request.urlopen", return_value=_ZipResp(bad_zip)):
                res = updater.download_and_stage_update("https://github.com/a/b/r.zip", "bad.zip", tmp)
            self.assertFalse(res["ok"])
            self.assertIn("unsafe path", res["error"])


if __name__ == "__main__":
    unittest.main()
