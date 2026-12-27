#!/usr/bin/env python3
"""Unit tests for scripts/rolling_release.py."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rolling_release as rr  # noqa: E402


class RollingReleaseTests(unittest.TestCase):
    def test_manifest_round_trip_and_table_render(self) -> None:
        manifest = {
            "windows_portable": {
                "asset": "MuseScore-Studio-Windows-Portable-x64.zip",
                "sha": "ecad6616301eabcdef1234567890",
                "build_number": "261227063",
                "updated_at": "2026-12-27 06:40",
            },
            "windows_x64": {
                "asset": "MuseScore-Studio-Windows-x64.zip",
                "sha": "ecad6616301eabcdef1234567890",
                "build_number": "261227063",
                "updated_at": "2026-12-27 06:41",
            },
        }
        body = rr.render_release_body(manifest, source_repo="musescore/MuseScore", source_ref="main")
        self.assertIn("| `windows_portable` |", body)
        self.assertIn("| `windows_x64` |", body)
        self.assertIn("`ecad6616301e`", body)

        parsed = rr.parse_manifest(body)
        self.assertEqual(parsed, manifest)

    def test_check_targets_match_sha_detects_missing_and_stale(self) -> None:
        manifest = {
            "windows_portable": {
                "asset": "MuseScore-Studio-Windows-Portable-x64.zip",
                "sha": "ecad6616301e9999",
            },
            "linux_x64": {
                "asset": "MuseScore-Studio-Linux-x64.AppImage",
                "sha": "1111222233334444",
            },
        }
        ok, missing = rr.check_targets_match_sha(manifest, ["windows_portable"], "ecad6616301e")
        self.assertTrue(ok)
        self.assertEqual(missing, [])

        ok2, missing2 = rr.check_targets_match_sha(
            manifest,
            ["windows_portable", "windows_x64", "linux_x64"],
            "ecad6616301e",
        )
        self.assertFalse(ok2)
        self.assertEqual(missing2, ["windows_x64", "linux_x64"])

    def test_parse_asset_specs(self) -> None:
        got = rr.parse_asset_specs(["windows_portable=/tmp/a.zip", "windows_x64=/tmp/b.zip"])
        self.assertEqual(got, [("windows_portable", "/tmp/a.zip"), ("windows_x64", "/tmp/b.zip")])
        with self.assertRaises(ValueError):
            rr.parse_asset_specs(["missing_equals"])
        with self.assertRaises(ValueError):
            rr.parse_asset_specs(["windows_portable="])


if __name__ == "__main__":
    unittest.main()
