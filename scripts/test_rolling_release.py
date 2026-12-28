#!/usr/bin/env python3
"""Unit tests for scripts/rolling_release.py."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rolling_release as rr  # noqa: E402


class RollingReleaseTests(unittest.TestCase):
    def test_manifest_round_trip_and_table_render(self) -> None:
        manifest = {
            "windows_portable": {
                "asset": "MuseScore-Studio-Windows-Portable-x86_64.zip",
                "sha": "ecad6616301eabcdef1234567890",
                "build_number": "261227063",
                "updated_at": "2026-12-27 06:40",
            },
            "windows_x64": {
                "asset": "MuseScore-Studio-Windows-x86_64.zip",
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
                "asset": "MuseScore-Studio-Windows-Portable-x86_64.zip",
                "sha": "ecad6616301e9999",
            },
            "linux_x64": {
                "asset": "MuseScore-Studio-Linux-x86_64.AppImage",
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

    def test_cmd_publish_remerges_after_concurrent_overwrite(self) -> None:
        state = {"body": "", "edits": 0}
        concurrent_body = rr.render_release_body(
            {
                "macos_arm64": {
                    "asset": "MuseScore-Studio-macOS-arm64.dmg",
                    "sha": "060f3cbeb817",
                    "build_number": "261228010",
                    "updated_at": "2026-12-28 01:10",
                }
            }
        )

        def fake_subprocess_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=state["body"], stderr="")
            if cmd[:3] == ["gh", "release", "upload"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gh", "release", "edit"]:
                notes_idx = cmd.index("--notes-file") + 1
                with open(cmd[notes_idx], "r", encoding="utf-8") as fh:
                    written_body = fh.read()
                state["edits"] += 1
                if state["edits"] == 1:
                    # Simulate another OS lane overwriting the body right after our first edit.
                    state["body"] = concurrent_body
                else:
                    state["body"] = written_body
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        with tempfile.TemporaryDirectory() as tmpdir:
            asset_path = os.path.join(tmpdir, "MuseScore-Studio-Windows-x86_64.zip")
            with open(asset_path, "wb") as fh:
                fh.write(b"zip")

            with (
                mock.patch.object(rr.subprocess, "run", side_effect=fake_subprocess_run),
                mock.patch("time.sleep", return_value=None),
            ):
                rc = rr.main(
                    [
                        "--mode",
                        "publish",
                        "--repo",
                        "bakajikara/musescore-fast-build",
                        "--tag",
                        "nightly",
                        "--sha",
                        "060f3cbeb817",
                        "--build-number",
                        "261228010",
                        "--asset",
                        f"windows_x64={asset_path}",
                    ]
                )

        self.assertEqual(rc, 0)
        final_manifest = rr.parse_manifest(state["body"])
        self.assertIn("macos_arm64", final_manifest)
        self.assertIn("windows_x64", final_manifest)
        self.assertEqual(final_manifest["windows_x64"]["asset"], "MuseScore-Studio-Windows-x86_64.zip")
        self.assertIn(
            "[`MuseScore-Studio-Windows-x86_64.zip`]"
            "(https://github.com/bakajikara/musescore-fast-build/releases/download/nightly/MuseScore-Studio-Windows-x86_64.zip)",
            state["body"],
        )
        self.assertGreaterEqual(state["edits"], 2)

    def test_render_release_body_links_assets_when_release_repo_provided(self) -> None:
        manifest = {
            "linux_x64": {
                "asset": "MuseScore-Studio-Linux-x86_64.AppImage",
                "sha": "5b04a45979bca030",
                "build_number": "261228062",
                "updated_at": "2026-12-28 06:28",
            },
        }
        body = rr.render_release_body(
            manifest=manifest,
            source_repo="bakajikara/MuseScore",
            source_ref="feat/cross-staff-chords",
            tag="cross-staff-chords",
            release_repo="bakajikara/musescore-fast-build",
        )
        self.assertIn(
            "| `linux_x64` | [`MuseScore-Studio-Linux-x86_64.AppImage`]"
            "(https://github.com/bakajikara/musescore-fast-build/releases/download/"
            "cross-staff-chords/MuseScore-Studio-Linux-x86_64.AppImage) |",
            body,
        )

    def test_custom_tag_uses_branch_title_and_header(self) -> None:
        self.assertEqual(rr.default_release_title("nightly"), "MuseScore Studio Nightly (main)")
        self.assertEqual(rr.default_release_title("pr-12345"), "MuseScore Studio (pr-12345)")

        custom_body = rr.render_release_body(
            manifest={},
            source_repo="bakajikara/MuseScore",
            source_ref="fix/chord-dots",
            tag="pr-12345",
        )
        self.assertIn("Builds of `bakajikara/MuseScore@fix/chord-dots` (`pr-12345`).", custom_body)
        self.assertNotIn("Automated daily builds", custom_body)

        nightly_body = rr.render_release_body(
            manifest={},
            source_repo="musescore/MuseScore",
            source_ref="main",
            tag="nightly",
        )
        self.assertIn("Automated daily builds of `musescore/MuseScore@main`.", nightly_body)

    def test_ensure_release_exists_targets_empty_branch_when_present(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            if cmd[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="release not found")
            if cmd[:2] == ["gh", "api"] and cmd[2].endswith("/git/ref/heads/release-empty"):
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
            if cmd[:3] == ["gh", "release", "create"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch.object(rr.subprocess, "run", side_effect=fake_run):
            rr.ensure_release_exists(
                repo="bakajikara/musescore-fast-build",
                tag="test-tag",
                title="MuseScore Studio (test-tag)",
                initial_body="body\n",
            )

        create_cmds = [cmd for cmd in seen_cmds if cmd[:3] == ["gh", "release", "create"]]
        self.assertEqual(len(create_cmds), 1)
        self.assertIn("--target", create_cmds[0])
        target_idx = create_cmds[0].index("--target") + 1
        self.assertEqual(create_cmds[0][target_idx], "release-empty")

        # When release-empty does not exist, fall back cleanly without --target.
        seen_fallback: list[list[str]] = []

        def fake_run_missing(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen_fallback.append(cmd)
            if cmd[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="release not found")
            if cmd[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not Found")
            if cmd[:3] == ["gh", "release", "create"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch.object(rr.subprocess, "run", side_effect=fake_run_missing):
            rr.ensure_release_exists(
                repo="bakajikara/musescore-fast-build",
                tag="test-tag-2",
                title="MuseScore Studio (test-tag-2)",
                initial_body="body\n",
            )

        fallback_create = [cmd for cmd in seen_fallback if cmd[:3] == ["gh", "release", "create"]]
        self.assertEqual(len(fallback_create), 1)
        self.assertNotIn("--target", fallback_create[0])


if __name__ == "__main__":
    unittest.main()
