#!/usr/bin/env python3
"""Unit tests for scripts/appdir_runtime_cache.py."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import appdir_runtime_cache  # noqa: E402


class AppDirRuntimeCacheTests(unittest.TestCase):
    def test_key_changes_on_make_appimage_or_qml_import_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            appdir = os.path.join(tmp, "AppDir")
            repo = os.path.join(tmp, "repo")
            os.makedirs(os.path.join(appdir, "bin"))
            os.makedirs(os.path.join(repo, "src", "app"))
            make_sh = os.path.join(tmp, "make_appimage.sh")
            with open(make_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho v1\n")
            qml_path = os.path.join(repo, "src", "app", "Main.qml")
            with open(qml_path, "w", encoding="utf-8") as fh:
                fh.write("import QtQuick 2.15\nItem {}\n")

            k1 = appdir_runtime_cache.compute_runtime_key(
                appdir=appdir,
                target="linux_x64",
                qt_version="6.11.2",
                make_appimage_path=make_sh,
                repo_dir=repo,
            )
            k1_same = appdir_runtime_cache.compute_runtime_key(
                appdir=appdir,
                target="linux_x64",
                qt_version="6.11.2",
                make_appimage_path=make_sh,
                repo_dir=repo,
            )
            self.assertEqual(k1, k1_same)

            with open(qml_path, "w", encoding="utf-8") as fh:
                fh.write("import QtQuick 2.15\nimport QtQuick.Charts 6.0\nItem {}\n")
            k2 = appdir_runtime_cache.compute_runtime_key(
                appdir=appdir,
                target="linux_x64",
                qt_version="6.11.2",
                make_appimage_path=make_sh,
                repo_dir=repo,
            )
            self.assertNotEqual(k1, k2)

            with open(make_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho v2\n")
            k3 = appdir_runtime_cache.compute_runtime_key(
                appdir=appdir,
                target="linux_x64",
                qt_version="6.11.2",
                make_appimage_path=make_sh,
                repo_dir=repo,
            )
            self.assertNotEqual(k2, k3)

    def test_snapshot_save_and_restore_preserves_symlinks_and_deletions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            appdir1 = os.path.join(tmp, "AppDir1")
            cache_dir = os.path.join(tmp, "cache")
            snap = os.path.join(tmp, "pre.json")

            # Simulate cmake --install + usr -> . symlink before linuxdeploy.
            os.makedirs(os.path.join(appdir1, "bin"))
            os.makedirs(os.path.join(appdir1, "lib"))
            os.symlink(".", os.path.join(appdir1, "usr"))
            with open(os.path.join(appdir1, "bin", "mscore"), "wb") as fh:
                fh.write(b"mscore-v1")
            with open(os.path.join(appdir1, "lib", "libpipewire-0.3.so.0"), "wb") as fh:
                fh.write(b"pipewire-in-lib")

            appdir_runtime_cache.snapshot_pre(appdir1, snap)

            # Simulate linuxdeploy + make_appimage.sh mutations.
            os.makedirs(os.path.join(appdir1, "plugins", "platforms"))
            with open(os.path.join(appdir1, "lib", "libQt6Core.so.6.11.2"), "wb") as fh:
                fh.write(b"qt-core-bytes")
            os.symlink("libQt6Core.so.6.11.2", os.path.join(appdir1, "lib", "libQt6Core.so.6"))
            with open(os.path.join(appdir1, "plugins", "platforms", "libqxcb.so"), "wb") as fh:
                fh.write(b"xcb-plugin")
            with open(os.path.join(appdir1, "bin", "qt.conf"), "w", encoding="utf-8") as fh:
                fh.write("[Paths]\nPrefix = ..\n")
            os.remove(os.path.join(appdir1, "lib", "libpipewire-0.3.so.0"))

            meta = appdir_runtime_cache.save_runtime(appdir1, snap, cache_dir, key="abc1234567890def")
            self.assertEqual(meta["removed_files"], ["lib/libpipewire-0.3.so.0"])
            self.assertEqual(meta["added_count"], 4)

            # Fresh build AppDir with updated mscore binary.
            appdir2 = os.path.join(tmp, "AppDir2")
            os.makedirs(os.path.join(appdir2, "bin"))
            os.makedirs(os.path.join(appdir2, "lib"))
            os.symlink(".", os.path.join(appdir2, "usr"))
            with open(os.path.join(appdir2, "bin", "mscore"), "wb") as fh:
                fh.write(b"mscore-v2-fresh")
            with open(os.path.join(appdir2, "lib", "libpipewire-0.3.so.0"), "wb") as fh:
                fh.write(b"pipewire-in-lib")

            self.assertFalse(appdir_runtime_cache.restore_runtime(appdir2, cache_dir, key="wrongkey00000000"))
            self.assertTrue(appdir_runtime_cache.restore_runtime(appdir2, cache_dir, key="abc1234567890def"))

            # Fresh binary stayed intact, Qt files + symlink restored, removed lib deleted.
            with open(os.path.join(appdir2, "bin", "mscore"), "rb") as fh:
                self.assertEqual(fh.read(), b"mscore-v2-fresh")
            self.assertTrue(os.path.islink(os.path.join(appdir2, "lib", "libQt6Core.so.6")))
            self.assertEqual(os.readlink(os.path.join(appdir2, "lib", "libQt6Core.so.6")), "libQt6Core.so.6.11.2")
            self.assertTrue(os.path.isfile(os.path.join(appdir2, "plugins", "platforms", "libqxcb.so")))
            self.assertFalse(os.path.lexists(os.path.join(appdir2, "lib", "libpipewire-0.3.so.0")))


if __name__ == "__main__":
    unittest.main()
