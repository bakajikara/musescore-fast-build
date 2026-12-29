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
        self.assertEqual(
            arm_cmd,
            ["bash", "./buildscripts/ci/macos/build.sh", "-n", "261227130", "--build_mode", "devel", "--debug_info", "OFF"],
        )

        x64_cmd, x64_dir, x64_arch = ucc.build_upstream_macos_cmd("macos_x64", "261227130")
        self.assertEqual(x64_dir, "build.release")
        self.assertEqual(x64_arch, "x86_64")
        self.assertEqual(
            x64_cmd,
            ["bash", "./buildscripts/ci/macos/build.sh", "-n", "261227130", "--build_mode", "devel", "--debug_info", "OFF"],
        )

        # Older branches without --debug_info or --build_mode in build.sh must omit unknown CLI flags.
        with tempfile.TemporaryDirectory() as tmp:
            mac_sh = os.path.join(tmp, "buildscripts", "ci", "macos", "build.sh")
            lin_sh = os.path.join(tmp, "buildscripts", "ci", "linux", "build.sh")
            os.makedirs(os.path.dirname(mac_sh))
            os.makedirs(os.path.dirname(lin_sh))
            with open(mac_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n# legacy build.sh without debug or build_mode flag\n")
            with open(lin_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n# legacy build.sh with --arch and --build_mode\n")

            legacy_mac_cmd, _, _ = ucc.build_upstream_macos_cmd("macos_arm64", "261227130", repo_dir=tmp)
            legacy_lin_cmd, _ = ucc.build_upstream_linux_cmd("linux_x64", "261227130", repo_dir=tmp)
            self.assertNotIn("--debug_info", legacy_mac_cmd)
            self.assertNotIn("--build_mode", legacy_mac_cmd)
            self.assertNotIn("--debug_info", legacy_lin_cmd)
            self.assertIn("--arch", legacy_lin_cmd)
            self.assertIn("--build_mode", legacy_lin_cmd)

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

    def test_cmd_shim_cmake_skips_build_and_install_and_rewrites_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_cmake = os.path.join(tmp, "fake_cmake.py")
            log_file = os.path.join(tmp, "invocations.jsonl")
            marker = os.path.join(tmp, "marker.json")
            with open(fake_cmake, "w", encoding="utf-8") as fh:
                fh.write(
                    f"""#!{sys.executable}
import json, sys
with open({log_file!r}, "a", encoding="utf-8") as out:
    out.write(json.dumps(sys.argv[1:]) + "\\n")
"""
                )
            os.chmod(fake_cmake, os.stat(fake_cmake).st_mode | stat.S_IXUSR)

            base_argv = [
                "--mode",
                "shim-cmake",
                "--real-cmake",
                fake_cmake,
                "--marker-file",
                marker,
                "--cache-path",
                "/tmp/fb-cache",
                "--linker-flags=-fuse-ld=mold",
                "--",
            ]

            # Build and install invocations must be skipped without calling real cmake.
            rc_build = ucc.main(base_argv + ["--build", "build.release"])
            rc_install = ucc.main(base_argv + ["--install", "build.release", "--strip"])
            self.assertEqual(rc_build, 0)
            self.assertEqual(rc_install, 0)
            self.assertFalse(os.path.exists(log_file))
            self.assertFalse(os.path.exists(marker))

            # Script (-P) and version queries must pass through untouched.
            rc_script = ucc.main(base_argv + ["-P", "version.cmake"])
            rc_version = ucc.main(base_argv + ["--version"])
            self.assertEqual(rc_script, 0)
            self.assertEqual(rc_version, 0)
            self.assertFalse(os.path.exists(marker))

            # Preset configure invocation must inherit --preset and append -G FASTBuild + overrides.
            rc_cfg = ucc.main(
                base_argv
                + [
                    "--fresh",
                    "--preset",
                    "ci-linux-appimage-no-debug-info",
                    "-DMUSE_APP_BUILD_MODE=dev",
                    "-DCMAKE_BUILD_NUMBER=261229150",
                ]
            )
            self.assertEqual(rc_cfg, 0)
            self.assertTrue(os.path.isfile(marker))

            with open(log_file, "r", encoding="utf-8") as fh:
                calls = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[0], ["-P", "version.cmake"])
            self.assertEqual(calls[1], ["--version"])
            cfg_args = calls[2]
            self.assertIn("--fresh", cfg_args)
            self.assertIn("--preset", cfg_args)
            self.assertEqual(cfg_args[cfg_args.index("--preset") + 1], "ci-linux-appimage-no-debug-info")
            self.assertIn("-G", cfg_args)
            self.assertEqual(cfg_args[cfg_args.index("-G") + 1], "FASTBuild")
            self.assertIn("-DMUSE_COMPILE_USE_PCH=OFF", cfg_args)
            self.assertIn("-DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=mold", cfg_args)

    def test_build_upstream_commands_adapt_to_presets_and_legacy_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            win_bat = os.path.join(tmp, "buildscripts", "ci", "windows", "build.bat")
            lin_sh = os.path.join(tmp, "buildscripts", "ci", "linux", "build.sh")
            mac_sh = os.path.join(tmp, "buildscripts", "ci", "macos", "build.sh")
            for p in (win_bat, lin_sh, mac_sh):
                os.makedirs(os.path.dirname(p), exist_ok=True)

            # Preset-era scripts: Linux drops --arch; Windows/Linux/macOS require --build_mode and support --debug_info.
            with open(win_bat, "w", encoding="utf-8") as fh:
                fh.write('IF /I "%~1" == "--build_mode" SET BUILD_MODE=%~2\nIF /I "%~1" == "--debug_info" SET DEBUG_INFO=%~2\n')
            with open(lin_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n# --build_mode --debug_info --build-pipewire\n")
            with open(mac_sh, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n# --build_mode --debug_info\n")

            win_cmd = ucc.build_upstream_windows_cmd("windows_x64", "261229150", repo_dir=tmp)
            lin_cmd, lin_dir = ucc.build_upstream_linux_cmd("linux_x64", "261229150", repo_dir=tmp)
            mac_cmd, mac_dir, _ = ucc.build_upstream_macos_cmd("macos_arm64", "261229150", repo_dir=tmp)

            self.assertEqual(win_cmd[win_cmd.index("--build_mode") + 1], "devel")
            self.assertEqual(win_cmd[win_cmd.index("--debug_info") + 1], "OFF")
            self.assertEqual(lin_dir, "build.release")
            self.assertNotIn("--arch", lin_cmd)
            self.assertEqual(lin_cmd[lin_cmd.index("--build_mode") + 1], "devel")
            self.assertEqual(lin_cmd[lin_cmd.index("--debug_info") + 1], "OFF")
            self.assertEqual(mac_dir, "build.release")
            self.assertEqual(mac_cmd[mac_cmd.index("--build_mode") + 1], "devel")
            self.assertEqual(mac_cmd[mac_cmd.index("--debug_info") + 1], "OFF")

            # Legacy Windows build.bat without --build_mode or --debug_info must omit both flags.
            with open(win_bat, "w", encoding="utf-8") as fh:
                fh.write('IF /I "%1" == "-n" SET BUILD_NUMBER=%2\nIF /I "%1" == "--portable" SET BUILD_WIN_PORTABLE=%2\n')
            legacy_win_cmd = ucc.build_upstream_windows_cmd("windows_portable", "261229150", repo_dir=tmp)
            self.assertNotIn("--build_mode", legacy_win_cmd)
            self.assertNotIn("--debug_info", legacy_win_cmd)

    def test_filter_windows_build_bat_skips_vs_setup_and_wraps_cmake(self) -> None:
        preset_bat = (
            "REM @echo off\n"
            "REM cmake comment must stay untouched\n"
            "CALL buildscripts\\tools\\setup_vs_env.bat\n"
            "cmake --fresh --preset %PRESET% ^\n"
            "    -DMUSE_APP_BUILD_MODE=%MUSE_APP_BUILD_MODE% || EXIT /b 1\n"
            "cmake --build build.release || EXIT /b 1\n"
            "cmake --install build.release || EXIT /b 1\n"
            "bash ./buildscripts/ci/tools/make_version_env.sh %BUILD_NUMBER%\n"
        )
        shim_cmd = r"C:\Temp\fb-cmake-shim\shim_cmake.cmd"
        filtered = ucc.filter_windows_build_bat(preset_bat, shim_cmake_cmd=shim_cmd, skip_vs_setup=True)
        self.assertIn("\r\n", filtered)
        self.assertIn("REM cmake comment must stay untouched", filtered)
        self.assertNotIn("CALL buildscripts\\tools\\setup_vs_env.bat", filtered)
        self.assertIn(f'CALL "{shim_cmd}" --fresh --preset %PRESET% ^', filtered)
        self.assertIn(f'CALL "{shim_cmd}" --build build.release || EXIT /b 1', filtered)
        self.assertIn(f'CALL "{shim_cmd}" --install build.release || EXIT /b 1', filtered)

        kept_vs = ucc.filter_windows_build_bat(preset_bat, shim_cmake_cmd=shim_cmd, skip_vs_setup=False)
        self.assertIn("CALL buildscripts\\tools\\setup_vs_env.bat", kept_vs)

        legacy_bat = 'ECHO "MuseScore build"\nCALL ninja_build.bat -t installrelwithdebinfo || exit /b 1\n'
        filtered_legacy = ucc.filter_windows_build_bat(legacy_bat, shim_cmake_cmd=shim_cmd, skip_vs_setup=True)
        self.assertIn("CALL ninja_build.bat -t installrelwithdebinfo", filtered_legacy)
        self.assertNotIn(shim_cmd, filtered_legacy)

    def test_posix_preset_configure_skips_build_install_and_prepare_appdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_cmake = os.path.join(tmp, "fake_cmake.py")
            log_file = os.path.join(tmp, "cmake_calls.jsonl")
            marker = os.path.join(tmp, "marker.json")
            bash_env = os.path.join(tmp, "bash_env.sh")
            shim_bin = os.path.join(tmp, "bin")
            os.makedirs(shim_bin)

            with open(fake_cmake, "w", encoding="utf-8") as fh:
                fh.write(
                    f"""#!{sys.executable}
import json, sys
with open({log_file!r}, "a", encoding="utf-8") as out:
    out.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["-P", "version.cmake"]:
    print("-- MUSE_APP_VERSION 4.7.0")
"""
                )
            os.chmod(fake_cmake, os.stat(fake_cmake).st_mode | stat.S_IXUSR)

            ucc._write_bash_env(
                bash_env_path=bash_env,
                script_path=os.path.abspath(ucc.__file__),
                real_cmake=fake_cmake,
                marker_file=marker,
                cache_path="/tmp/fb-cache",
                linker_path="",
                revision="fef33b2",
                target_ref="main",
                linker_flags="-fuse-ld=mold",
                exit_on_ninja=True,
            )
            ucc._write_shim_cmake_posix(
                shim_path=os.path.join(shim_bin, "cmake"),
                script_path=os.path.abspath(ucc.__file__),
                real_cmake=fake_cmake,
                marker_file=marker,
                cache_path="/tmp/fb-cache",
                linker_path="",
                linker_flags="-fuse-ld=mold",
            )

            # Simulate PR #36224 linux/build.sh + vtest make_appimage.sh flow.
            mock_version = os.path.join(tmp, "make_version_env.sh")
            with open(mock_version, "w", encoding="utf-8") as fh:
                fh.write(
                    """#!/usr/bin/env bash
set -euo pipefail
VER=$(cmake -P version.cmake | sed -n -e 's/^.*MUSE_APP_VERSION  *//p')
echo "VERSION=${VER}.$1"
"""
                )

            mock_build = os.path.join(tmp, "mock_preset_build.sh")
            with open(mock_build, "w", encoding="utf-8") as fh:
                fh.write(
                    f"""#!/usr/bin/env bash
set -euo pipefail
cmake --fresh --preset ci-linux-appimage-no-debug-info -DMUSE_APP_BUILD_MODE=dev
cmake --build build.release
cmake --install build.release --strip
command cmake --build build.release
bash ./buildscripts/ci/linux/tools/prepare_appdir.sh build.release 4portabledev
bash "{mock_version}" 261229150
bash ./buildscripts/ci/linux/tools/make_appimage.sh /nonexistent foo.AppImage
exit 88
"""
                )

            env = os.environ.copy()
            env["BASH_ENV"] = bash_env
            env["PATH"] = shim_bin + os.pathsep + env.get("PATH", "")
            res = subprocess.run(["bash", mock_build], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertIn("VERSION=4.7.0.261229150", res.stdout)
            self.assertTrue(os.path.isfile(marker))

            with open(log_file, "r", encoding="utf-8") as fh:
                calls = [json.loads(line) for line in fh if line.strip()]
            # Only configure and -P version.cmake should hit real_cmake; all --build/--install calls are skipped.
            self.assertEqual(len(calls), 2)
            self.assertIn("ci-linux-appimage-no-debug-info", calls[0])
            self.assertEqual(calls[1], ["-P", "version.cmake"])


if __name__ == "__main__":
    unittest.main()
