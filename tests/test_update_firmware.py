import importlib.util
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).parents[1] / "3rd" / "update_firmware.py"
SPEC = importlib.util.spec_from_file_location("update_firmware", SCRIPT_PATH)
update_firmware = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(update_firmware)


class UpdateFirmwareTests(unittest.TestCase):
    def test_minimum_version_excludes_older_release(self):
        release = {"tag_name": "v1.1.1", "prerelease": False}

        self.assertFalse(
            update_firmware._should_include_release(release, False, False, "v1.2.0")
        )

    def test_minimum_version_allows_equal_and_newer_release(self):
        minimum = "v1.2.0"

        self.assertTrue(
            update_firmware._should_include_release(
                {"tag_name": "v1.2.0", "prerelease": False},
                False,
                False,
                minimum,
            )
        )
        self.assertTrue(
            update_firmware._should_include_release(
                {"tag_name": "v1.10.0", "prerelease": False},
                False,
                False,
                minimum,
            )
        )


if __name__ == "__main__":
    unittest.main()
