import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import base64
import hashlib
import hmac
import struct

import requests

from v3 import update_json as updater


def firmware():
    return {
        "firmwareId": "2116203305757151233", "firmwareName": " CyberKey ",
        "firmwareDescription": '{"format":"markdown","content":"Description"}',
        "coverUrl": "https://example.com/cover.png", "developer": {"userId": "123", "nickname": "Alice"},
        "supportedDevices": [{"deviceSlug": "cardputer"}, {"deviceSlug": "cardputer-adv"}],
        "versions": [{"versionId": "2117748756900839425", "versionName": "1.3.0",
                      "publishTime": "2026-11-04T10:43:34+08:00", "binFileName": "CyberKey-complete.bin",
                      "binary": {"verified": True, "url": "https://example.com/file.bin"}}],
    }


class CatalogTests(unittest.TestCase):
    def test_full_urls_exact_slugs_and_shared_fid(self):
        row = firmware()
        items, unresolved = updater.build_catalog([row])
        self.assertFalse(unresolved)
        self.assertEqual([i["category"] for i in items], ["cardputer", "cardputer-adv"])
        self.assertEqual({i["fid"] for i in items}, {row["firmwareId"]})
        self.assertEqual(len({i["_id"] for i in items}), 2)
        self.assertEqual(items[0]["cover"], row["coverUrl"])
        self.assertEqual(items[0]["versions"][0]["file"], "https://example.com/file.bin")
        self.assertEqual(items[0]["description"], "Description")
        self.assertEqual(row["firmwareName"], " CyberKey ")

    def test_version_device_overrides_firmware(self):
        row = firmware()
        row["versions"][0]["supportedDevices"] = [{"deviceSlug": "sticks3"}]
        items, _ = updater.build_catalog([row])
        self.assertEqual(items[0]["category"], "sticks3")
        self.assertEqual(items[0]["_id"], row["firmwareId"])

    def test_unresolved_versions_remain_in_source(self):
        row = firmware()
        row["versions"][0]["binary"] = {"verified": False, "url": None, "reason": "no_public_binary"}
        items, unresolved = updater.build_catalog([row])
        self.assertEqual(items, [])
        self.assertEqual(unresolved[0]["versionId"], row["versions"][0]["versionId"])
        self.assertEqual(len(row["versions"]), 1)

    def test_versions_sorted_by_publication(self):
        row = firmware()
        version = deepcopy(row["versions"][0])
        version.update(versionId="2", versionName="1.0", publishTime="2025-01-01T00:00:00+08:00")
        row["versions"].append(version)
        items, _ = updater.build_catalog([row])
        self.assertEqual([v["version"] for v in items[0]["versions"]], ["1.0", "1.3.0"])

    def test_analysis_fields_are_preserved_in_catalog_build(self):
        row = firmware()
        row["versions"][0].update(
            Fs=4096,
            ao=65536,
            install={"analysis": {"method": "partition_table"}, "target": "cardputer"},
        )
        items, _ = updater.build_catalog([row])
        self.assertEqual(items[0]["versions"][0]["Fs"], 4096)
        self.assertEqual(items[0]["versions"][0]["install"]["analysis"]["method"], "partition_table")
        self.assertEqual(
            [item["versions"][0]["install"]["target"] for item in items],
            ["cardputer", "cardputer-adv"],
        )

    def test_analysis_metadata_is_propagated_to_raw_firmware(self):
        raw = {"firmwares": [firmware()]}
        items, _ = updater.build_catalog(raw["firmwares"])
        items[0]["versions"][0].update(
            Fs=4096,
            ao=65536,
            install={"analysis": {"method": "partition_table"}, "target": "cardputer"},
        )

        updater.propagate_analysis_to_raw(raw, items)

        version = raw["firmwares"][0]["versions"][0]
        self.assertEqual(version["Fs"], 4096)
        self.assertEqual(version["install"]["analysis"]["method"], "partition_table")

    def test_metadata_migrates_only_for_same_binary_and_text(self):
        items, _ = updater.build_catalog([firmware()])
        old = deepcopy(items)
        old[0]["versions"][0].update(s=1, install={"target": "old"})
        old[0].update(description_en="English", esp="s3")
        updater.preserve_metadata(items, old)
        self.assertEqual(items[0]["versions"][0]["s"], 1)
        self.assertEqual(items[0]["versions"][0]["install"]["target"], "cardputer")
        self.assertEqual(old[0]["versions"][0]["install"]["target"], "old")
        self.assertEqual(items[0]["description_en"], "English")
        items[0]["description"] = "Changed"
        del items[0]["description_en"]
        updater.preserve_metadata(items, old)
        self.assertNotIn("description_en", items[0])

    def test_legacy_filename_matches_full_url(self):
        self.assertEqual(updater.file_key("a.bin"), updater.file_key(updater.OSS + "/firmware/a.bin"))


class ApiTests(unittest.TestCase):
    def setUp(self):
        updater.LOCAL.__dict__.clear()

    def test_signing_headers_match_webburner_protocol(self):
        key = bytes(range(32))
        current = {
            "sessionId": "abcdefghijklmnopqrstuvwxyz",
            "key": key,
            "serverTime": 123456,
            "receivedAt": 10,
            "expiresAt": 999999,
        }
        nonce_bytes = b"x" * 16
        nonce = base64.urlsafe_b64encode(nonce_bytes).rstrip(b"=").decode()
        fields = (
            "1", "webburner", current["sessionId"], "GET", "/api/v1/devices",
            "", "", updater.EMPTY_SHA256, updater.EMPTY_SHA256, "CN", "",
            "124456", nonce,
        )
        message = b"".join(struct.pack(">I", len(value)) + value.encode() for value in fields)
        expected = base64.urlsafe_b64encode(
            hmac.new(key, message, hashlib.sha256).digest()
        ).rstrip(b"=").decode()
        with patch.object(updater, "signing_session", return_value=current), \
             patch.object(updater.time, "monotonic", return_value=11), \
             patch.object(updater.os, "urandom", return_value=nonce_bytes):
            headers = updater.signing_headers(updater.API + "/devices")
        self.assertEqual(headers["X-WB-Signature"], expected)

    @patch.object(updater.time, "sleep")
    @patch.object(updater, "session")
    @patch.object(updater, "signing_headers", return_value={})
    def test_api_forbidden_is_distinguished_from_other_http_errors(self, sign, session, sleep):
        response = Mock(status_code=403)
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        session.return_value.get.return_value = response
        with self.assertRaises(updater.ApiForbidden):
            updater.api_get("/devices")
        self.assertEqual(session.return_value.get.call_count, 4)

        response.status_code = 500
        with self.assertRaises(updater.ApiError) as error:
            updater.api_get("/devices")
        self.assertNotIsInstance(error.exception, updater.ApiForbidden)

    def test_allowed_forbidden_preserves_catalogs_and_change_flag(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "v3").mkdir()
            (root / "v2").mkdir()
            raw = root / "v3/all_device_firmware.json"
            v2 = root / "v2/all_device_firmware.json"
            env = root / "github_env"
            raw.write_text('{"firmwares": []}', encoding="utf-8")
            v2.write_text('[{"existing": true}]', encoding="utf-8")
            env.write_text("FILES_ADDED=true\n", encoding="utf-8")
            with patch.object(updater, "ROOT", root), \
                 patch.object(updater.sys, "argv", ["update_json.py", "--allow-api-forbidden"]), \
                 patch.dict(updater.os.environ, {"GITHUB_ENV": str(env)}), \
                 patch.object(updater, "fetch_catalog", side_effect=updater.ApiForbidden("403")), \
                 patch.object(updater, "atomic_json") as write:
                updater.main()
            write.assert_not_called()
            self.assertEqual(raw.read_text(encoding="utf-8"), '{"firmwares": []}')
            self.assertEqual(v2.read_text(encoding="utf-8"), '[{"existing": true}]')
            self.assertEqual(env.read_text(encoding="utf-8"), "FILES_ADDED=true\n")

    @patch.object(updater, "fetch_catalog", side_effect=updater.ApiForbidden("403"))
    @patch.object(updater.sys, "argv", ["update_json.py"])
    def test_forbidden_fails_without_opt_in(self, fetch):
        with self.assertRaises(updater.ApiForbidden):
            updater.main()

    @patch.object(updater, "fetch_catalog", side_effect=updater.ApiError("HTTP 500"))
    @patch.object(updater.sys, "argv", ["update_json.py", "--allow-api-forbidden"])
    def test_other_api_errors_fail_with_opt_in(self, fetch):
        with self.assertRaises(updater.ApiError):
            updater.main()

    def test_listing_identity_ignores_counters_and_permissions(self):
        row = firmware()
        changed = deepcopy(row)
        changed.update(statistics={"downloadCount": 50}, editable=False)
        self.assertEqual(updater.listing_identity(row), updater.listing_identity(changed))
        changed["updatedAt"] = "2026-11-05"
        self.assertNotEqual(updater.listing_identity(row), updater.listing_identity(changed))

    @patch.object(updater, "api_get")
    def test_pagination_uses_total_not_requested_page_size(self, get):
        get.side_effect = [{"rows": [1, 2], "total": 3}, {"rows": [3], "total": 3}]
        self.assertEqual(updater.paginate("/firmwares", page_size=50), [1, 2, 3])
        self.assertEqual(get.call_args.kwargs["pageNum"], 2)

    @patch.object(updater, "api_get")
    def test_incomplete_pagination_fails(self, get):
        get.side_effect = [{"rows": [1], "total": 3}, {"rows": [], "total": 3}]
        with self.assertRaises(updater.ApiError):
            updater.paginate("/firmwares")

    @patch.object(updater.time, "sleep")
    def test_probe_retries_transient_errors_and_closes_streams(self, sleep):
        client = Mock()
        failed, success = Mock(status_code=503), Mock(status_code=206)
        client.get.side_effect = [requests.ConnectionError(), failed, success]
        self.assertTrue(updater.is_public_file(client, "https://example.com/fw.bin"))
        failed.close.assert_called_once()
        success.close.assert_called_once()

    @patch.object(updater.time, "sleep")
    def test_persistent_failure_is_not_missing_file(self, sleep):
        client = Mock()
        client.get.side_effect = requests.Timeout()
        with self.assertRaises(updater.ApiError):
            updater.is_public_file(client, "https://example.com/fw.bin")

    @patch.object(updater, "is_public_file", return_value=False)
    def test_id_rule_requires_validation(self, probe):
        row = firmware()
        version = row["versions"][0]
        result = updater.resolve_binary(row, version)
        self.assertFalse(result["verified"])
        self.assertIsNone(result["url"])
        self.assertIn("/2117748756900839426.bin", result["candidates"][0])
        self.assertEqual(len(result["candidates"]), 2)

    @patch.object(updater, "is_public_file")
    def test_sources_are_not_treated_as_binaries(self, probe):
        row = firmware()
        row["versions"][0]["binFileName"] = "source.ino"
        self.assertEqual(updater.resolve_binary(row, row["versions"][0])["reason"], updater.REASON_UNSUPPORTED_FILE)
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
