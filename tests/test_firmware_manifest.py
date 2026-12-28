import struct
import unittest
from unittest.mock import patch

from script.firmware_manifest import (
    analyze_remote_firmware,
    analyze_remote_firmware_batch,
    build_install_from_legacy,
    detect_esp,
    detect_esp_from_image,
    needs_retry,
    parse_esp_image_size,
    parse_partition_table,
)


class FakeResponse:
    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, content, accept_ranges=True, etag='"test-etag"'):
        self.content = content
        self.accept_ranges = accept_ranges
        self.etag = etag
        self.get_calls = []

    def head(self, url, allow_redirects=True, timeout=20):
        headers = {
            "Content-Length": str(len(self.content)),
            "ETag": self.etag,
        }
        if self.accept_ranges:
            headers["Accept-Ranges"] = "bytes"
        return FakeResponse(200, headers=headers)

    def get(self, url, headers=None, stream=True, timeout=20):
        range_header = (headers or {}).get("Range")
        self.get_calls.append(range_header)
        if range_header and range_header.startswith("bytes="):
            start_text, end_text = range_header[len("bytes="):].split("-", 1)
            start = int(start_text)
            end = int(end_text)
            return FakeResponse(206, self.content[start:end + 1], {
                "Content-Length": str(end - start + 1),
                "Content-Range": f"bytes {start}-{end}/{len(self.content)}",
            })
        return FakeResponse(200, self.content, {"Content-Length": str(len(self.content))})


class StatusSession:
    def __init__(self, status):
        self.status = status
        self.get_calls = 0

    def head(self, url, allow_redirects=True, timeout=20):
        return FakeResponse(self.status)

    def get(self, url, headers=None, stream=True, timeout=20):
        self.get_calls += 1
        return FakeResponse(self.status)


class UrlSession:
    """Serve conteúdos diferentes por URL (firmware x bootloader)."""

    def __init__(self, files):
        self.files = files
        self.sessions = {url: FakeSession(content) for url, content in files.items()}

    def head(self, url, allow_redirects=True, timeout=20):
        return self.sessions[url].head(url, allow_redirects, timeout)

    def get(self, url, headers=None, stream=True, timeout=20):
        return self.sessions[url].get(url, headers=headers, stream=stream, timeout=timeout)


class NotFoundSession:
    def head(self, url, allow_redirects=True, timeout=20):
        return FakeResponse(404)

    def get(self, url, headers=None, stream=True, timeout=20):
        return FakeResponse(404)


def esp_image(segment_data=b"ABCD", hash_appended=False, chip_id=0):
    header = bytearray(24)
    header[0] = 0xE9
    header[1] = 1
    struct.pack_into("<H", header, 12, chip_id)
    header[23] = 1 if hash_appended else 0
    image = bytes(header)
    image += struct.pack("<II", 0x3F400020, len(segment_data))
    image += segment_data
    checksum_offset = ((len(image) + 1 + 15) // 16) * 16 - 1
    image += b"\x00" * (checksum_offset - len(image))
    image += b"\xEF"
    if hash_appended:
        image += b"H" * 32
    return image


def partition_entry(type_id, subtype_id, offset, size, label):
    label_bytes = label.encode("ascii")[:16].ljust(16, b"\x00")
    return b"\xAA\x50" + bytes([type_id, subtype_id]) + struct.pack("<II", offset, size) + label_bytes + b"\x00" * 4


class FirmwareManifestTests(unittest.TestCase):
    def test_parse_esp_image_size(self):
        image = esp_image(b"12345678")
        size = parse_esp_image_size(lambda offset, length: image[offset:offset + length], 0)
        self.assertEqual(size, 64)

    def test_parse_esp_image_size_with_hash(self):
        image = esp_image(b"12345678", hash_appended=True)
        size = parse_esp_image_size(lambda offset, length: image[offset:offset + length], 0)
        self.assertEqual(size, 96)

    def test_parse_partition_table(self):
        table = (
            partition_entry(0x00, 0x10, 0x10000, 0x200000, "ota_0")
            + partition_entry(0x01, 0x81, 0x210000, 0x100000, "sys")
            + b"\xFF" * 32
        )
        partitions = parse_partition_table(table)
        self.assertEqual(len(partitions), 2)
        self.assertEqual(partitions[0]["offset"], 0x10000)
        self.assertEqual(partitions[1]["label"], "sys")

    def test_build_install_from_legacy(self):
        version = {
            "Fs": 0x300000,
            "ao": 0x10000,
            "as": 0x200000,
            "s": 0,
            "f": 1,
            "fo": 0x210000,
            "fs": 0x100000,
            "f2": 0,
        }
        manifest = build_install_from_legacy(version, {"category": "cardputer"})
        self.assertEqual(manifest["format"], "merged")
        self.assertEqual(manifest["app"]["source_offset"], 0x10000)
        self.assertEqual(manifest["partitions"][1]["label"], "sys")
        self.assertEqual(manifest["analysis"]["confidence"], "legacy")

    def test_analyze_remote_direct_app(self):
        content = esp_image(b"abcd")
        session = FakeSession(content)
        version = {"version": "1", "file": "firmware.bin"}
        item = {"category": "stickc"}

        analyze_remote_firmware(version, item, session=session)

        self.assertEqual(version["Fs"], len(content))
        self.assertTrue(version["nb"])
        self.assertEqual(version["install"]["format"], "app")
        self.assertEqual(version["install"]["app"]["source_offset"], 0)
        self.assertEqual(version["install"]["analysis"]["method"], "file_size")

    def test_analyze_remote_merged_partition_table(self):
        image = esp_image(b"abcdefgh")
        content = bytearray(0x320000)
        content[0x8000:0x8000 + 96] = (
            partition_entry(0x00, 0x10, 0x10000, 0x200000, "ota_0")
            + partition_entry(0x01, 0x81, 0x210000, 0x100000, "sys")
            + b"\xFF" * 32
        )
        content[0x10000:0x10000 + len(image)] = image
        session = FakeSession(bytes(content))
        version = {"version": "1", "file": "https://example.test/fw.bin"}
        item = {"category": "cardputer"}

        analyze_remote_firmware(version, item, session=session)

        self.assertEqual(version["ao"], 0x10000)
        self.assertEqual(version["as"], 64)
        self.assertEqual(version["f"], 1)
        self.assertEqual(version["install"]["analysis"]["method"], "partition_table")
        self.assertEqual(version["install"]["app"]["image_size"], 64)
        self.assertEqual(version["install"]["app"]["partition_size"], 0x200000)

    def test_analyze_remote_partition_table_at_0x9000(self):
        image = esp_image(b"abcdefgh", chip_id=0x12)
        content = bytearray(0x130000)
        content[0x9000:0x9000 + 160] = (
            partition_entry(0x01, 0x02, 0xA000, 0x6000, "nvs")
            + partition_entry(0x01, 0x01, 0x10000, 0x1000, "phy_init")
            + partition_entry(0x00, 0x00, 0x20000, 0x100000, "factory")
            + partition_entry(0x01, 0x82, 0x120000, 0x10000, "storage")
            + b"\xFF" * 32
        )
        content[0x20000:0x20000 + len(image)] = image
        session = FakeSession(bytes(content))
        version = {"version": "1", "file": "https://example.test/fw_9000.bin"}

        analyze_remote_firmware(version, {"category": "core-p4x"}, session=session)

        self.assertEqual(version["ao"], 0x20000)
        self.assertEqual(version["as"], 64)
        self.assertEqual(version["install"]["analysis"]["method"], "partition_table")
        self.assertEqual(version["install"]["analysis"]["partition_table_offset"], 0x9000)
        self.assertEqual(version["install"]["app"]["partition_size"], 0x100000)
        self.assertEqual(version["install"]["partitions"][1]["label"], "storage")

    def test_analyze_remote_rejects_malformed_partition_table_candidate(self):
        content = bytearray(0x30000)
        content[0x9000:0x9000 + 32] = partition_entry(0x00, 0x00, 0x20000, 0x1234, "factory")
        session = FakeSession(bytes(content))
        version = {"version": "1", "file": "https://example.test/bad_table.bin"}

        analyze_remote_firmware(version, {"category": "core-p4x"}, session=session)

        self.assertEqual(version["install"]["analysis"]["method"], "file_size")
        self.assertIn("No valid partition table found", version["install"]["analysis"]["warnings"][0])

    def test_analyze_remote_full_flash_dump_measures_app_image(self):
        image = esp_image(b"abcdefgh")
        content = bytearray(4 << 20)
        content[0x8000:0x8000 + 64] = (
            partition_entry(0x00, 0x10, 0x10000, 0x3F0000, "ota_0")
            + b"\xFF" * 32
        )
        content[0x10000:0x10000 + len(image)] = image
        session = FakeSession(bytes(content))
        version = {"version": "1", "file": "https://example.test/flash_dump.bin"}
        item = {"category": "cardputer"}

        analyze_remote_firmware(version, item, session=session)

        self.assertEqual(session.get_calls, ["bytes=0-69631", None])
        self.assertEqual(version["ao"], 0x10000)
        self.assertEqual(version["as"], 64)
        self.assertEqual(version["install"]["app"]["image_size"], 64)
        self.assertEqual(version["install"]["app"]["partition_size"], 0x3F0000)

    def test_analyze_remote_measures_when_payload_exists_after_declared_app_size(self):
        image = esp_image(b"abcdefgh")
        content = bytearray(0x1C0000)
        content[0x8000:0x8000 + 96] = (
            partition_entry(0x00, 0x10, 0x10000, 0x200000, "ota_0")
            + partition_entry(0x01, 0x81, 0x180000, 0x40000, "sys")
            + b"\xFF" * 32
        )
        content[0x10000:0x10000 + len(image)] = image
        content[0x180000:0x1C0000] = b"D" * 0x40000
        session = FakeSession(bytes(content))
        version = {
            "version": "1",
            "file": "https://example.test/merged_with_data.bin",
            "as": 0x120000,
        }
        item = {"category": "cardputer"}

        analyze_remote_firmware(version, item, session=session)

        self.assertEqual(session.get_calls, ["bytes=0-69631", None])
        self.assertEqual(version["as"], 64)
        self.assertEqual(version["install"]["app"]["image_size"], 64)
        self.assertEqual(version["install"]["app"]["partition_size"], 0x200000)

    def test_analyze_remote_404_marks_invalid(self):
        version = {"version": "1", "file": "missing.bin"}
        item = {"category": "cardputer"}

        analyze_remote_firmware(version, item, session=NotFoundSession())

        self.assertTrue(version["invalid"])
        self.assertIn("analysis_error", version)
        self.assertNotIn("install", version)

    def test_detect_esp_reads_chip_id_from_header(self):
        self.assertEqual(detect_esp_from_image(esp_image(chip_id=9)), "s3")
        self.assertEqual(detect_esp_from_image(esp_image(chip_id=0x17)), "c5")
        self.assertEqual(detect_esp_from_image(b"\xff" * 0x1000 + esp_image(chip_id=0)), "32")
        self.assertEqual(detect_esp_from_image(b"\xff" * 0x2000 + esp_image(chip_id=0x12)), "p4")
        self.assertIsNone(detect_esp_from_image(b"\x00" * 64))

    def test_detect_esp_prefers_chip_id_over_strings(self):
        # Firmware S3 que cita "esp32s2" em alguma biblioteca.
        self.assertEqual(detect_esp(esp_image(b"esp32s2 esp32s3", chip_id=9)), "s3")

    def test_analyze_remote_uses_bootloader_chip(self):
        # App sem chip_id confiável (string de outro chip), bootloader S3.
        firmware = esp_image(b"esp32s2__", chip_id=0xFFFF)
        session = UrlSession({
            "https://x/firmware.bin": firmware,
            "https://x/bootloader.bin": esp_image(chip_id=9),
        })
        version = {"version": "1", "file": "https://x/firmware.bin", "bootloader": "https://x/bootloader.bin"}
        item = {"category": "t-deck", "esp": "32"}

        analyze_remote_firmware(version, item, session=session)

        self.assertEqual(item["esp"], "s3")
        self.assertNotIn("invalid", version)

    @patch("script.firmware_manifest.DOWNLOAD_RETRY_DELAYS", (0, 0))
    def test_analyze_remote_403_is_retryable(self):
        session = StatusSession(403)
        version = {"version": "1", "file": "https://x/firmware.bin"}

        analyze_remote_firmware(version, {"category": "t-deck"}, session=session)

        self.assertEqual(session.get_calls, 3)
        self.assertTrue(version["invalid"])
        self.assertTrue(version["analysis_retry"])
        self.assertTrue(needs_retry(version))

    def test_analyze_remote_cloudflare_challenge_is_permanent(self):
        class ChallengeSession(StatusSession):
            def get(self, url, headers=None, stream=True, timeout=20):
                self.get_calls += 1
                return FakeResponse(403, headers={"cf-mitigated": "challenge"})

        session = ChallengeSession(403)
        version = {"version": "1", "file": "https://x/firmware.bin"}

        analyze_remote_firmware(version, {"category": "t-deck"}, session=session)

        self.assertEqual(session.get_calls, 1)
        self.assertTrue(version["invalid"])
        self.assertNotIn("analysis_retry", version)
        self.assertFalse(needs_retry(version))

    def test_needs_retry_on_legacy_403_error(self):
        version = {
            "invalid": True,
            "analysis_error": "Failed to read firmware header: HTTPError: 403 Client Error: Forbidden for url: x",
        }
        self.assertTrue(needs_retry(version))
        version["analysis_error"] = "Failed to read firmware header: HTTPError: 404 Client Error: Not Found"
        self.assertFalse(needs_retry(version))

    def test_analyze_remote_batch_handles_null_install(self):
        version = {"version": "1", "file": "firmware.bin", "install": None}
        item = {"name": "edge-case", "category": "cardputer"}

        with patch("script.firmware_manifest.analyze_remote_firmware", return_value=version):
            result = analyze_remote_firmware_batch([(item, version)], max_workers=1)

        self.assertEqual(result["errors"], [])


if __name__ == "__main__":
    unittest.main()
