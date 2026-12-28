#!/usr/bin/env python3
"""Unit tests for upstream_cmake_configure.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import upstream_cmake_configure as ucc  # noqa: E402


class UpstreamCmakeConfigureTests(unittest.TestCase):
    def test_is_configure_invocation(self) -> None:
        self.assertTrue(ucc.is_configure_invocation(["..", "-GNinja", "-DCMAKE_BUILD_TYPE=RelWithDebInfo"]))
        self.assertTrue(ucc.is_configure_invocation(["..", "-DCMAKE_BUILD_TYPE=Release"]))
        self.assertFalse(ucc.is_configure_invocation([]))
        self.assertFalse(ucc.is_configure_invocation(["--version"]))
        self.assertFalse(ucc.is_configure_invocation(["--build", "."]))
        self.assertFalse(ucc.is_configure_invocation(["--install", "."]))
        self.assertFalse(ucc.is_configure_invocation(["-P", "script.cmake"]))
        self.assertFalse(ucc.is_configure_invocation(["-E", "copy", "a", "b"]))

    def test_rewrite_cmake_args_inherits_new_upstream_flags_and_strips_cmd_quotes(self) -> None:
        upstream_args = [
            "..",
            "-GNinja",
            "-DCMAKE_BUILD_TYPE=RelWithDebInfo",
            "-DMUSE_MODULE_VST=\"ON\"",
            "-DMUSE_MODULE_DIAGNOSTICS_CRASHREPORT_URL=\"\"\"\"",
            "-DMUSE_NEW_FUTURE_FLAG=ON",
            "-DCMAKE_UNITY_BUILD=ON",
            "-DMUSE_COMPILE_USE_COMPILER_CACHE=ON",
            "-DCMAKE_LINKER=old-link.exe",
        ]
        got = ucc.rewrite_cmake_args(
            upstream_args,
            cache_path="D:/a/.fbuild-cache",
            linker_path="C:/Program Files/LLVM/bin/lld-link.exe",
        )
        self.assertIn("-G", got)
        self.assertEqual(got[got.index("-G") + 1], "FASTBuild")
        self.assertNotIn("-GNinja", got)
        self.assertIn("-DMUSE_MODULE_VST=ON", got)
        self.assertIn("-DMUSE_MODULE_DIAGNOSTICS_CRASHREPORT_URL=", got)
        self.assertIn("-DMUSE_NEW_FUTURE_FLAG=ON", got)
        self.assertIn("-DCMAKE_UNITY_BUILD=OFF", got)
        self.assertNotIn("-DCMAKE_UNITY_BUILD=ON", got)
        self.assertIn("-DMUSE_COMPILE_USE_COMPILER_CACHE=OFF", got)
        self.assertNotIn("-DMUSE_COMPILE_USE_COMPILER_CACHE=ON", got)
        self.assertIn("-DCMAKE_FASTBUILD_CACHE_PATH=D:/a/.fbuild-cache", got)
        self.assertIn("-DCMAKE_FASTBUILD_USE_LIGHTCACHE=OFF", got)
        self.assertIn("-DCMAKE_FASTBUILD_DISABLE_OUTPUT_PRECHECK_EXEC=ON", got)
        self.assertIn("-DCMAKE_LINKER=C:/Program Files/LLVM/bin/lld-link.exe", got)
        self.assertNotIn("-DCMAKE_LINKER=old-link.exe", got)

    def test_rewrite_cmake_args_handles_split_generator_flag(self) -> None:
        got = ucc.rewrite_cmake_args(
            ["..", "-G", "Ninja Multi-Config", "-DMUSE_FOO=1"],
            cache_path="D:/a/.fbuild-cache",
        )
        self.assertEqual(got[:4], ["..", "-G", "FASTBuild", "-DMUSE_FOO=1"])
        self.assertFalse(any(a.startswith("-DCMAKE_LINKER=") for a in got))

    def test_bash_env_shims_cmake_ninja_and_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_cmake = os.path.join(tmp, "fake_cmake.py")
            recorded = os.path.join(tmp, "recorded.json")
            marker = os.path.join(tmp, "marker.json")
            bash_env = os.path.join(tmp, "bash_env.sh")

            with open(fake_cmake, "w", encoding="utf-8") as fh:
                fh.write(
                    f"""#!{sys.executable}
import json, sys
if sys.argv[1:] == ["--version"]:
    print("cmake version 4.1.0")
    sys.exit(0)
with open({recorded!r}, "w", encoding="utf-8") as out:
    json.dump(sys.argv[1:], out)
"""
                )
            os.chmod(fake_cmake, os.stat(fake_cmake).st_mode | stat.S_IXUSR)

            ucc._write_bash_env(
                bash_env_path=bash_env,
                script_path=os.path.abspath(ucc.__file__),
                real_cmake=fake_cmake,
                marker_file=marker,
                cache_path="D:/a/.fbuild-cache",
                linker_path="C:/Program Files/LLVM/bin/lld-link.exe",
                revision="abc1234",
                target_ref="feat/demo",
            )

            script = os.path.join(tmp, "mock_ninja_build.sh")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(
                    """#!/usr/bin/env bash
set -euo pipefail
REV=$(git rev-parse --short=7 HEAD)
BR=$(git rev-parse --abbrev-ref HEAD)
test "$REV" = "abc1234"
test "$BR" = "feat/demo"
cmake --version >/dev/null
ninja --version | grep -q "fastbuild-shim"
cmake .. -GNinja -DMUSE_NEW_UPSTREAM=ON -DMUSE_MODULE_VST='"ON"'
ninja -j 8
ninja install
"""
                )

            env = os.environ.copy()
            env["BASH_ENV"] = bash_env
            res = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertTrue(os.path.isfile(marker))
            with open(recorded, "r", encoding="utf-8") as fh:
                captured = json.load(fh)
            self.assertIn("-G", captured)
            self.assertEqual(captured[captured.index("-G") + 1], "FASTBuild")
            self.assertIn("-DMUSE_NEW_UPSTREAM=ON", captured)
            self.assertIn("-DMUSE_MODULE_VST=ON", captured)
            self.assertIn("-DCMAKE_LINKER=C:/Program Files/LLVM/bin/lld-link.exe", captured)
            self.assertIn("-DCMAKE_EXE_LINKER_FLAGS=/MANIFESTUAC:NO", captured)

    def test_build_upstream_windows_cmd_switches_portable_flag(self) -> None:
        portable_cmd = ucc.build_upstream_windows_cmd("windows_portable", "261227063")
        x64_cmd = ucc.build_upstream_windows_cmd("windows_x64", "261227063")
        self.assertEqual(portable_cmd[portable_cmd.index("--portable") + 1], "ON")
        self.assertEqual(x64_cmd[x64_cmd.index("--portable") + 1], "OFF")
        self.assertEqual(x64_cmd[x64_cmd.index("-n") + 1], "261227063")

    def test_rewrite_cmake_args_applies_linux_mold_linker_flags_and_disables_pch(self) -> None:
        got = ucc.rewrite_cmake_args(
            ["..", "-GNinja", "-DMUSE_COMPILE_USE_PCH=ON", "-DCMAKE_EXE_LINKER_FLAGS=-Wl,--as-needed"],
            cache_path="/tmp/fbuild-cache",
            linker_flags="-fuse-ld=mold",
        )
        self.assertIn("-DMUSE_COMPILE_USE_PCH=OFF", got)
        self.assertNotIn("-DMUSE_COMPILE_USE_PCH=ON", got)
        self.assertIn("-DCMAKE_EXE_LINKER_FLAGS=-Wl,--as-needed -fuse-ld=mold", got)
        self.assertIn("-DCMAKE_SHARED_LINKER_FLAGS=-fuse-ld=mold", got)
        self.assertIn("-DCMAKE_MODULE_LINKER_FLAGS=-fuse-ld=mold", got)

    def test_build_upstream_linux_cmd(self) -> None:
        x64_cmd, x64_dir = ucc.build_upstream_linux_cmd("linux_x64", "261227063")
        self.assertEqual(x64_dir, "build.release")
        self.assertIn("--build-pipewire", x64_cmd)
        self.assertEqual(x64_cmd[x64_cmd.index("-n") + 1], "261227063")
        self.assertEqual(x64_cmd[x64_cmd.index("--debug_info") + 1], "OFF")

        utest_cmd, utest_dir = ucc.build_upstream_linux_cmd("utest", "261227063")
        self.assertEqual(utest_dir, "build.debug")
        self.assertIn("./buildscripts/ci/linux/build_utest.sh", utest_cmd)
        self.assertNotIn("--debug_info", utest_cmd)

        vtest_cmd, vtest_dir = ucc.build_upstream_linux_cmd("vtest", "261227063")
        self.assertEqual(vtest_dir, "build.debug")
        self.assertIn("./buildscripts/ci/vtests/build_and_pack.sh", vtest_cmd)
        self.assertNotIn("--debug_info", vtest_cmd)

    def test_linux_bash_env_stops_after_cmake_on_ninja_and_skips_make_appimage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_cmake = os.path.join(tmp, "fake_cmake.py")
            marker = os.path.join(tmp, "marker.json")
            bash_env = os.path.join(tmp, "bash_env.sh")
            with open(fake_cmake, "w", encoding="utf-8") as fh:
                fh.write(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
            os.chmod(fake_cmake, os.stat(fake_cmake).st_mode | stat.S_IXUSR)

            ucc._write_bash_env(
                bash_env_path=bash_env,
                script_path=os.path.abspath(ucc.__file__),
                real_cmake=fake_cmake,
                marker_file=marker,
                cache_path="/tmp/fb-cache",
                linker_path="",
                revision="abc1234",
                target_ref="main",
                linker_flags="-fuse-ld=mold",
                exit_on_ninja=True,
            )

            outer = os.path.join(tmp, "outer.sh")
            inner = os.path.join(tmp, "ninja_build.sh")
            with open(inner, "w", encoding="utf-8") as fh:
                fh.write(
                    """#!/usr/bin/env bash
set -euo pipefail
cmake .. -GNinja -DCMAKE_BUILD_TYPE=Debug
ninja -j 4
# Must never execute past ninja -j 4 during configure-only pass
exit 99
"""
                )
            with open(outer, "w", encoding="utf-8") as fh:
                fh.write(
                    f"""#!/usr/bin/env bash
set -euo pipefail
bash "{inner}"
echo "POST_NINJA_OK"
bash ./buildscripts/ci/linux/tools/make_appimage.sh /nonexistent foo.AppImage
# Must never execute past make_appimage.sh during configure-only pass
exit 88
"""
                )
            env = os.environ.copy()
            env["BASH_ENV"] = bash_env
            res = subprocess.run(["bash", outer], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertIn("POST_NINJA_OK", res.stdout)
            self.assertTrue(os.path.isfile(marker))

    def test_build_upstream_macos_cmd_and_arch_override(self) -> None:
        arm_cmd, arm_dir, arm_arch = ucc.build_upstream_macos_cmd("macos_arm64", "261227130")
        self.assertEqual(arm_dir, "build.release")
        self.assertEqual(arm_arch, "arm64")
        self.assertEqual(arm_cmd, ["bash", "./buildscripts/ci/macos/build.sh", "-n", "261227130", "--debug_info", "OFF"])

        x64_cmd, x64_dir, x64_arch = ucc.build_upstream_macos_cmd("macos_x86_64", "261227130")
        self.assertEqual(x64_dir, "build.release")
        self.assertEqual(x64_arch, "x86_64")
        self.assertEqual(x64_cmd, ["bash", "./buildscripts/ci/macos/build.sh", "-n", "261227130", "--debug_info", "OFF"])

        # Older branches without --debug_info in build.sh must omit the unknown CLI flag.
        with tempfile.TemporaryDirectory() as tmp:
            mac_sh = os.path.join(tmp, "buildscripts", "ci", "macos", "build.sh")
            lin_sh = os.path.join(tmp, "buildscripts", "ci", "linux", "build.sh")
            os.makedirs(os.path.dirname(mac_sh))
            os.makedirs(os.path.dirname(lin_sh))
            with open(mac_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n# legacy build.sh without debug flag\n")
            with open(lin_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n# legacy build.sh without debug flag\n")

            legacy_mac_cmd, _, _ = ucc.build_upstream_macos_cmd("macos_arm64", "261227130", repo_dir=tmp)
            legacy_lin_cmd, _ = ucc.build_upstream_linux_cmd("linux_x64", "261227130", repo_dir=tmp)
            self.assertNotIn("--debug_info", legacy_mac_cmd)
            self.assertNotIn("--debug_info", legacy_lin_cmd)

        got = ucc.rewrite_cmake_args(
            [
                "..",
                "-GNinja",
                "-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64",
                "-DMUE_BUILD_MACOS_INTEGRATION=ON",
                "-UCMAKE_CXX_FLAGS_RELWITHDEBINFO",
            ],
            cache_path="/tmp/fbuild-macos",
            osx_arch="arm64",
            extra_cmake_args=[
                "-DMUE_BUILD_MACOS_INTEGRATION=OFF",
                "-DCMAKE_CXX_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG",
            ],
        )
        self.assertIn("-DCMAKE_OSX_ARCHITECTURES=arm64", got)
        self.assertNotIn("-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64", got)
        self.assertIn("-DMUE_BUILD_MACOS_INTEGRATION=OFF", got)
        self.assertNotIn("-DMUE_BUILD_MACOS_INTEGRATION=ON", got)
        self.assertIn("-DCMAKE_CXX_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG", got)
        self.assertNotIn("-UCMAKE_CXX_FLAGS_RELWITHDEBINFO", got)


if __name__ == "__main__":
    unittest.main()
