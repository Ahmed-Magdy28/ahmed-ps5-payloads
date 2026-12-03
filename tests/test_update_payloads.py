import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import catalog
import update_payloads


class UpdatePayloadsTests(unittest.TestCase):
    def setUp(self):
        self.previous = Path.cwd()
        self.temporary = tempfile.TemporaryDirectory()
        os.chdir(self.temporary.name)

    def tearDown(self):
        os.chdir(self.previous)
        self.temporary.cleanup()

    def test_default_mirror_points_to_ahmed_fork(self):
        self.assertEqual(update_payloads.DEFAULT_MIRROR_REPO, "Ahmed-Magdy28/ahmed-ps5-payloads")
        self.assertIn("Ahmed-Magdy28/ahmed-ps5-payloads", update_payloads.BASE_URL)

    def test_get_repo_info(self):
        self.assertEqual(
            update_payloads.get_repo_info("https://github.com/phantomptr/ps5upload/releases"),
            ("github.com", "phantomptr", "ps5upload"),
        )
        self.assertEqual(
            update_payloads.get_repo_info("https://git.etawen.dev/earthonion/garlic-savemgr/releases"),
            ("git.etawen.dev", "earthonion", "garlic-savemgr"),
        )

    def test_is_newer_version(self):
        self.assertTrue(update_payloads.is_newer_version("v13.0.20", "v13.0.21"))
        self.assertTrue(update_payloads.is_newer_version("v1.9", "v1.10"))
        self.assertTrue(update_payloads.is_newer_version("1.7beta12", "1.7beta13"))
        self.assertTrue(update_payloads.is_newer_version("1.7beta12", "1.7"))
        self.assertTrue(update_payloads.is_newer_version("2.5B", "2.5"))
        self.assertTrue(update_payloads.is_newer_version("38108724867", "38108724868"))
        self.assertTrue(update_payloads.is_newer_version("HYPERHEN_V0_9_5", "HYPERHEN_V0_9_6"))
        self.assertTrue(update_payloads.is_newer_version("HYPERHEN_V0_9_5", "HYPERHEN_V1_0_0"))
        self.assertTrue(update_payloads.is_newer_version("vk-285-355", "vk-286-356"))

        self.assertFalse(update_payloads.is_newer_version("v13.0.20", "v13.0.20"))
        self.assertFalse(update_payloads.is_newer_version("v13.0.20", "v13.0.19"))
        self.assertFalse(update_payloads.is_newer_version("1.7", "1.7beta12"))
        self.assertFalse(update_payloads.is_newer_version("2.5", "2.5B"))
        self.assertFalse(update_payloads.is_newer_version("HYPERHEN_V0_9_5", "HYPERHEN_V0_9_5"))
        self.assertFalse(update_payloads.is_newer_version("HYPERHEN_V0_9_5", "HYPERHEN_V0_9_4"))
        self.assertFalse(update_payloads.is_newer_version("vk-285-355", "vk-285-354"))

    def test_select_release_asset(self):
        item = {
            "name": "zftpd",
            "version": "v1.7.1",
            "asset_pattern": "zhttp",
            "source_direct": "https://github.com/seregonwar/zftpd/releases/download/v1.7.1/zftpd-ps5-zhttp-v1.7.1.elf",
        }
        release = {
            "tag_name": "v1.8.0",
            "assets": [
                {"name": "zftpd-ps5-v1.8.0.elf", "browser_download_url": "https://example.invalid/plain.elf"},
                {"name": "zftpd-ps5-zhttp-v1.8.0.elf", "browser_download_url": "https://example.invalid/zhttp.elf"},
            ],
        }
        selected = update_payloads.select_release_asset(item, "zftpd", release)
        self.assertIsNotNone(selected)
        self.assertEqual(selected["name"], "zftpd-ps5-zhttp-v1.8.0.elf")

    def test_dry_run_does_not_modify_catalog(self):
        entry = {
            "id": "demo",
            "name": "Demo",
            "filename": "Demo_v1.0.0.elf",
            "url": "https://github.com/itsPLK/ps5-payloads-mirror/releases/download/payloads-mirror/Demo_v1.0.0.elf",
            "source": "https://github.com/example/demo/releases",
            "source_direct": "https://github.com/example/demo/releases/download/v1.0.0/demo.elf",
            "description": "Demo payload",
            "last_update": "2026-01-01",
            "version": "v1.0.0",
            "category": "Utilities & Tools",
            "checksum": "0" * 64,
            "icon_key": "abc123",
        }
        catalog.save_catalog([entry])
        before_v2 = Path("payloads_v2.json").read_text(encoding="utf-8")

        fake_release = {
            "tag_name": "v1.1.0",
            "published_at": "2026-02-02T12:00:00Z",
            "assets": [
                {
                    "name": "demo.elf",
                    "browser_download_url": "https://github.com/example/demo/releases/download/v1.1.0/demo.elf",
                }
            ],
        }

        with mock.patch.object(update_payloads, "get_mirror_assets", return_value=set()), \
             mock.patch.object(update_payloads, "get_latest_release", return_value=fake_release):
            rc = update_payloads.update_payloads(dry_run=True)

        self.assertEqual(rc, 0)
        self.assertEqual(Path("payloads_v2.json").read_text(encoding="utf-8"), before_v2)
        self.assertFalse(Path("payloads").exists())

    def test_live_update_preserves_metadata_and_computes_sha256(self):
        entry = {
            "id": "demo",
            "name": "Demo Payload",
            "filename": "demo_v1.0.0.elf",
            "url": "https://github.com/itsPLK/ps5-payloads-mirror/releases/download/payloads-mirror/demo_v1.0.0.elf",
            "source": "https://github.com/example/demo/releases",
            "source_direct": "https://github.com/example/demo/releases/download/v1.0.0/demo.elf",
            "description": "Preserved description",
            "last_update": "2026-01-01",
            "version": "v1.0.0",
            "category": "Utilities & Tools",
            "checksum": "0" * 64,
            "icon_key": "deadbeef",
        }
        catalog.save_catalog([entry])

        payload_bytes = b"\x7fELFfake-ps5-payload-bytes"
        expected_sha256 = hashlib.sha256(payload_bytes).hexdigest()
        fake_release = {
            "tag_name": "v1.1.0",
            "published_at": "2026-03-04T05:06:07Z",
            "assets": [
                {
                    "name": "demo.elf",
                    "browser_download_url": "https://github.com/example/demo/releases/download/v1.1.0/demo.elf",
                }
            ],
        }

        def fake_download(url, filename):
            os.makedirs(update_payloads.PAYLOADS_DIR, exist_ok=True)
            Path(update_payloads.PAYLOADS_DIR, filename).write_bytes(payload_bytes)
            return True

        with mock.patch.object(update_payloads, "get_mirror_assets", return_value=set()), \
             mock.patch.object(update_payloads, "get_latest_release", return_value=fake_release), \
             mock.patch.object(update_payloads, "download_file", side_effect=fake_download), \
             mock.patch.object(update_payloads, "cleanup_and_record_stats"):
            rc = update_payloads.update_payloads(dry_run=False)

        self.assertEqual(rc, 0)
        v2 = json.loads(Path("payloads_v2.json").read_text(encoding="utf-8"))
        self.assertEqual(v2["icons_url"], "icons.json")
        updated_entry = v2["payloads"][0]
        self.assertEqual(updated_entry["id"], "demo")
        self.assertEqual(updated_entry["name"], "Demo Payload")
        self.assertEqual(updated_entry["version"], "v1.1.0")
        self.assertEqual(updated_entry["filename"], "demo_v1.1.0.elf")
        self.assertEqual(updated_entry["url"], f"{update_payloads.BASE_URL}/demo_v1.1.0.elf")
        self.assertEqual(
            updated_entry["source_direct"],
            "https://github.com/example/demo/releases/download/v1.1.0/demo.elf",
        )
        self.assertEqual(updated_entry["checksum"], expected_sha256)
        self.assertEqual(updated_entry["last_update"], "2026-03-04")
        self.assertEqual(updated_entry["description"], "Preserved description")
        self.assertEqual(updated_entry["category"], "Utilities & Tools")
        self.assertEqual(updated_entry["icon_key"], "deadbeef")


if __name__ == "__main__":
    unittest.main()
