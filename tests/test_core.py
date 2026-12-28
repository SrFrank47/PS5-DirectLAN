#!/usr/bin/env python3
"""Suite de pruebas unitarias offline para PS5 DirectLAN."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from ps5_media_extractor import __app_name__, __version__
from ps5_media_extractor.desktop_utils import _converted_destination, scan_jxr_captures
from ps5_media_extractor.garlic_client import (
    https_origin,
    is_daily_limit_error,
    is_suspended_error,
    parse_account_response,
    parse_stats_response,
)
from ps5_media_extractor.garlic_jobs import (
    GarlicJobError,
    _parse_too_large,
    _safe_extract_zip,
    group_backup_slots,
    sfo_account_id,
)
from ps5_media_extractor.media_transfer import sanitize_windows_component
from ps5_media_extractor.save_restore import _extract_user_account_hex
from ps5_media_extractor.web_ui import _web_assets_dir


class TestMetadataAndWebAssets(unittest.TestCase):
    def test_package_metadata(self) -> None:
        self.assertEqual(__app_name__, "PS5 DirectLAN")
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+")

    def test_web_assets_exist_and_have_placeholders(self) -> None:
        web_dir = _web_assets_dir()
        index_html = (web_dir / "index.html").read_text(encoding="utf-8")
        self.assertTrue((web_dir / "styles.css").is_file())
        self.assertTrue((web_dir / "app.js").is_file())
        self.assertIn("__SESSION_TOKEN__", index_html)
        self.assertIn("__APP_VERSION__", index_html)


class TestGarlicClientParsing(unittest.TestCase):
    def test_https_origin_fallback(self) -> None:
        self.assertEqual(
            https_origin("https://garlicsaves.com/api/v1"), "https://garlicsaves.com"
        )
        self.assertEqual(
            https_origin("http://inseguro.local"), "https://garlicsaves.com"
        )

    def test_parse_account_priority_active(self) -> None:
        now_ms = 1_800_000_000_000.0  # ~2027-01-15 UTC
        res = parse_account_response(
            {
                "username": "Tester",
                "supporter": True,
                "subscription_type": "one_time",
                "supporter_until": "2027-01-30T12:00:00Z",
                "auto_renew": False,
            },
            now_ms=now_ms,
        )
        self.assertEqual(res["state"], "ok")
        self.assertEqual(res["username"], "Tester")
        self.assertTrue(res["priorityActive"])
        self.assertEqual(res["membership"]["plan"], "oneTime")
        self.assertGreater(res["membership"]["daysLeft"], 10)

    def test_parse_stats_free_queue_suspended(self) -> None:
        res = parse_stats_response(
            {
                "queued": 2,
                "workers_online": 10,
                "free_queued": 0,
                "free_queue_closed": True,
                "free_queue_cooldown": False,
                "free_queue_reopen_in": 0,
                "priority_queued": 2,
                "stats": {"rate": "97%"},
                "op_stats": [
                    {
                        "operation": "decrypt",
                        "done": 90,
                        "failed": 10,
                        "total": 100,
                        "rate": "90%",
                    },
                ],
            }
        )
        self.assertEqual(res["state"], "ok")
        self.assertEqual(res["level"], "ok")
        self.assertTrue(res["freeQueueSuspended"])
        self.assertEqual(len(res["operations"]), 1)

    def test_error_classifiers(self) -> None:
        self.assertTrue(is_daily_limit_error("Daily job limit reached (50 jobs/day)"))
        self.assertTrue(is_suspended_error("Free queue is paused for supporters only"))
        self.assertFalse(is_suspended_error("Queue full, try again in 5 minutes"))


class TestGarlicJobsAndRestoreHelpers(unittest.TestCase):
    def test_sfo_account_id_little_endian(self) -> None:
        self.assertEqual(sfo_account_id("0011223344556677"), "7766554433221100")
        self.assertEqual(sfo_account_id("6106A65F2BDEEEDD"), "ddeede2b5fa60661")
        with self.assertRaises(GarlicJobError):
            sfo_account_id("0000000000000000")
        with self.assertRaises(GarlicJobError):
            sfo_account_id("not-hex")

    def test_parse_too_large_message(self) -> None:
        msg = _parse_too_large("File too large: sdimg_SAVE is 507MB, max is 64MB")
        self.assertIsNotNone(msg)
        self.assertIn("507 MB", msg or "")
        self.assertIn("64 MB", msg or "")

    def test_group_backup_slots_ps4_pairs_bin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "slot0").write_bytes(b"img")
            (root / "slot0.bin").write_bytes(b"bin")
            fake_backup = SimpleNamespace(
                backup_dir=root,
                save_type="savedata",
                files=[
                    {"relative_file": "slot0", "size": 3},
                    {"relative_file": "slot0.bin", "size": 3},
                ],
            )
            slots = group_backup_slots(fake_backup)  # type: ignore[arg-type]
            self.assertEqual(len(slots), 1)
            self.assertEqual(slots[0]["slot_name"], "slot0")
            self.assertEqual(len(slots[0]["files"]), 2)
            self.assertEqual(slots[0]["size"], 6)

    def test_safe_extract_zip_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            evil_zip = tmp_path / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            with self.assertRaises(GarlicJobError):
                _safe_extract_zip(evil_zip, tmp_path / "out")

    def test_extract_user_account_hex_handles_signed_int_and_uuid(self) -> None:
        self.assertEqual(
            _extract_user_account_hex({"uuid": "6106a65f2bdeeede"}),
            "6106a65f2bdeeede",
        )
        # SQLite devuelve enteros > 2^63-1 como negativos en complemento a dos
        self.assertEqual(
            _extract_user_account_hex({"account_id": -1}),
            "ffffffffffffffff",
        )
        self.assertIsNone(_extract_user_account_hex({"account_id": 0}))

    def test_sanitize_windows_component(self) -> None:
        cleaned = sanitize_windows_component(
            'Game: "Test" <1>/\\*? ', fallback="fallback"
        )
        for bad in '<>:"/\\|?*':
            self.assertNotIn(bad, cleaned)


class TestJxrUtilities(unittest.TestCase):
    def test_scan_jxr_and_converted_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cap = root / "MiJuego" / "Capturas"
            cap.mkdir(parents=True)
            jxr1 = cap / "foto1.jxr"
            jxr2 = cap / "foto2.jxr"
            jxr1.write_bytes(b"dummy1")
            jxr2.write_bytes(b"dummy2")

            dst1 = _converted_destination(jxr1, "png")
            self.assertEqual(
                dst1, root / "MiJuego" / "Capturas_Convertidas" / "foto1.png"
            )
            dst1.parent.mkdir(parents=True, exist_ok=True)
            dst1.write_bytes(b"pngdata")

            summary = scan_jxr_captures(root, fmt="png")
            self.assertEqual(summary["total_jxr"], 2)
            self.assertEqual(summary["already_converted"], 1)
            self.assertEqual(summary["pending"], 1)


if __name__ == "__main__":
    unittest.main()
