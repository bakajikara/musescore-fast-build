#!/usr/bin/env python3
"""Configure MuseScore with FASTBuild while inheriting upstream build script CMake flags."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile


FASTBUILD_OVERRIDE_KEYS = {
    "CMAKE_UNITY_BUILD",
    "MUSE_COMPILE_USE_COMPILER_CACHE",
    "MUSE_COMPILE_USE_PCH",
    "CMAKE_LINKER",
    "CMAKE_FASTBUILD_CACHE_PATH",
    "CMAKE_FASTBUILD_USE_LIGHTCACHE",
    "CMAKE_FASTBUILD_DISABLE_OUTPUT_PRECHECK_EXEC",
}

LINUX_TARGETS = {"linux_x64", "vtest", "utest"}
MACOS_TARGETS = {"macos_arm64": "arm64", "macos_x64": "x86_64"}

LINKER_FLAG_VARS = (
    "CMAKE_EXE_LINKER_FLAGS",
    "CMAKE_SHARED_LINKER_FLAGS",
    "CMAKE_MODULE_LINKER_FLAGS",
)

SETUP_VS_ENV_RE = re.compile(r"^\s*call\s+[^\r\n]*setup_vs_env\.bat\b", re.IGNORECASE)
CMAKE_CMD_RE = re.compile(r"^(\s*)(?:cmake(?:\.exe)?)(?=\s|$)", re.IGNORECASE)


def is_build_or_install_invocation(args: list[str]) -> bool:
    """Return True when cmake args invoke build or install steps that should be skipped during configure."""
    for arg in args:
        if arg in ("--build", "--install"):
            return True
    return False


def is_configure_invocation(args: list[str]) -> bool:
    """Return True when cmake args represent a project configure step."""
    if not args:
        return False
    non_configure_flags = {
        "--version",
        "-version",
        "--help",
        "-h",
        "-H",
        "--build",
        "--install",
        "--open",
        "--workflow",
        "-E",
        "-P",
        "--find-package",
        "--system-information",
    }
    for arg in args:
        if arg in non_configure_flags:
            return False
    return True


def _extract_define_key(arg: str) -> str:
    """Return the CMake cache variable name from a -D argument, or empty string."""
    if not arg.startswith("-D"):
        return ""
    body = arg[2:]
    if "=" not in body:
        return ""
    name = body.split("=", 1)[0]
    if ":" in name:
        name = name.split(":", 1)[0]
    return name


def _normalize_define_arg(arg: str) -> str:
    """Strip literal outer double quotes introduced by cmd.exe SET VAR="VAL" assignments."""
    if not arg.startswith("-D") or "=" not in arg:
        return arg
    prefix, val = arg.split("=", 1)
    while len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1]
    return f"{prefix}={val}"


def rewrite_cmake_args(
    args: list[str],
    cache_path: str,
    linker_path: str = "",
    linker_flags: str = "",
    osx_arch: str = "",
    extra_cmake_args: list[str] | None = None,
) -> list[str]:
    """Rewrite upstream Ninja CMake args to FASTBuild and apply FASTBuild overrides."""
    rewritten: list[str] = []
    replaced_generator = False
    existing_linker_flags: dict[str, list[str]] = {k: [] for k in LINKER_FLAG_VARS}
    extra_override_keys = {k for a in (extra_cmake_args or []) if (k := _extract_define_key(a))}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-G" and i + 1 < len(args):
            rewritten.extend(["-G", "FASTBuild"])
            replaced_generator = True
            i += 2
            continue
        if arg.startswith("-G") and len(arg) > 2:
            rewritten.extend(["-G", "FASTBuild"])
            replaced_generator = True
            i += 1
            continue

        if arg.startswith("-U") and len(arg) > 2 and arg[2:] in extra_override_keys:
            i += 1
            continue
        key = _extract_define_key(arg)
        if key in FASTBUILD_OVERRIDE_KEYS:
            i += 1
            continue
        if osx_arch and key == "CMAKE_OSX_ARCHITECTURES":
            i += 1
            continue
        if key and key in extra_override_keys:
            i += 1
            continue
        if (linker_path and key == "CMAKE_EXE_LINKER_FLAGS") or (linker_flags and key in existing_linker_flags):
            normalized = _normalize_define_arg(arg)
            val = normalized.split("=", 1)[1].strip()
            if val:
                existing_linker_flags[key].append(val)
            i += 1
            continue

        rewritten.append(_normalize_define_arg(arg))
        i += 1

    if not replaced_generator:
        rewritten.extend(["-G", "FASTBuild"])

    # Keep CMAKE_UNITY_BUILD=OFF so FASTBuild enables per-target UNITY_BUILD while skipping third-party targets,
    # and disable PCH because GCC/Clang/MSVC precompiled headers reduce FASTBuild cacheability and distribution.
    rewritten.extend(
        [
            "-DCMAKE_UNITY_BUILD=OFF",
            "-DMUSE_COMPILE_USE_COMPILER_CACHE=OFF",
            "-DMUSE_COMPILE_USE_PCH=OFF",
            f"-DCMAKE_FASTBUILD_CACHE_PATH={cache_path}",
            "-DCMAKE_FASTBUILD_USE_LIGHTCACHE=OFF",
            "-DCMAKE_FASTBUILD_DISABLE_OUTPUT_PRECHECK_EXEC=ON",
        ]
    )
    if osx_arch:
        rewritten.append(f"-DCMAKE_OSX_ARCHITECTURES={osx_arch}")
    if extra_cmake_args:
        rewritten.extend(extra_cmake_args)
    if linker_path:
        rewritten.append(f"-DCMAKE_LINKER={linker_path}")
        # Prevent lld-link from synthesizing an asm.v1 trustInfo that corrupts merged manifests (ms_asmv1:level).
        merged_flags = " ".join(existing_linker_flags["CMAKE_EXE_LINKER_FLAGS"])
        if "/manifestuac:no" not in merged_flags.lower():
            merged_flags = (merged_flags + " /MANIFESTUAC:NO").strip()
        if linker_flags and linker_flags not in merged_flags:
            merged_flags = (merged_flags + " " + linker_flags).strip()
        rewritten.append(f"-DCMAKE_EXE_LINKER_FLAGS={merged_flags}")
    elif linker_flags:
        for var_name in LINKER_FLAG_VARS:
            merged_flags = " ".join(existing_linker_flags[var_name])
            if linker_flags not in merged_flags:
                merged_flags = (merged_flags + " " + linker_flags).strip()
            rewritten.append(f"-D{var_name}={merged_flags}")

    return rewritten


def _to_bash_path(path: str) -> str:
    """Convert a native path to a forward-slash path usable by Git Bash and POSIX sh."""
    return os.path.abspath(path).replace("\\", "/")


def _batch_quote(arg: str) -> str:
    """Quote an argument for inclusion in a Windows .cmd batch script."""
    escaped = arg.replace("%", "%%")
    return f'"{escaped}"'


def _write_shim_cmake_posix(
    shim_path: str,
    script_path: str,
    real_cmake: str,
    marker_file: str,
    cache_path: str,
    linker_path: str = "",
    linker_flags: str = "",
    osx_arch: str = "",
    extra_cmake_args: list[str] | None = None,
) -> None:
    """Write a POSIX executable cmake shim script for PATH interception."""
    cmd_parts = [
        shlex.quote(_to_bash_path(sys.executable)),
        shlex.quote(_to_bash_path(script_path)),
        "--mode",
        "shim-cmake",
        "--real-cmake",
        shlex.quote(_to_bash_path(real_cmake)),
        "--marker-file",
        shlex.quote(_to_bash_path(marker_file)),
        "--cache-path",
        shlex.quote(cache_path),
    ]
    if linker_path:
        cmd_parts.extend(["--linker", shlex.quote(linker_path)])
    if linker_flags:
        cmd_parts.append(f"--linker-flags={shlex.quote(linker_flags)}")
    if osx_arch:
        cmd_parts.append(f"--osx-arch={shlex.quote(osx_arch)}")
    for extra_arg in extra_cmake_args or []:
        cmd_parts.append(f"--extra-cmake-arg={shlex.quote(extra_arg)}")

    content = "#!/usr/bin/env bash\nexec " + " ".join(cmd_parts) + ' -- "$@"\n'
    with open(shim_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.chmod(shim_path, os.stat(shim_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _write_shim_cmake_cmd(
    shim_path: str,
    script_path: str,
    real_cmake: str,
    marker_file: str,
    cache_path: str,
    linker_path: str = "",
    linker_flags: str = "",
    osx_arch: str = "",
    extra_cmake_args: list[str] | None = None,
) -> None:
    """Write a Windows .cmd cmake shim script invoked via CALL from filtered build.bat."""
    cmd_parts = [
        _batch_quote(os.path.abspath(sys.executable)),
        _batch_quote(os.path.abspath(script_path)),
        "--mode",
        "shim-cmake",
        "--real-cmake",
        _batch_quote(os.path.abspath(real_cmake)),
        "--marker-file",
        _batch_quote(os.path.abspath(marker_file)),
        "--cache-path",
        _batch_quote(cache_path),
    ]
    if linker_path:
        cmd_parts.extend(["--linker", _batch_quote(linker_path)])
    if linker_flags:
        cmd_parts.append(_batch_quote(f"--linker-flags={linker_flags}"))
    if osx_arch:
        cmd_parts.append(_batch_quote(f"--osx-arch={osx_arch}"))
    for extra_arg in extra_cmake_args or []:
        cmd_parts.append(_batch_quote(f"--extra-cmake-arg={extra_arg}"))

    content = "@echo off\r\n" + " ".join(cmd_parts) + " -- %*\r\nexit /b %ERRORLEVEL%\r\n"
    with open(shim_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)


def filter_windows_build_bat(bat_text: str, shim_cmake_cmd: str, skip_vs_setup: bool) -> str:
    """Rewrite direct cmake calls in Windows build.bat to CALL the shim and optionally skip VS env setup."""
    out_lines: list[str] = []
    for line in bat_text.splitlines():
        stripped = line.lstrip()
        upper = stripped.upper()
        is_comment = stripped.startswith("::") or upper.startswith("REM ") or upper == "REM"
        if not is_comment:
            if skip_vs_setup and SETUP_VS_ENV_RE.match(line):
                out_lines.append("REM skipped by fast-build (VS env already initialized)")
                continue
            cmake_match = CMAKE_CMD_RE.match(line)
            if cmake_match:
                indent = cmake_match.group(1)
                tail = line[cmake_match.end() :]
                out_lines.append(f'{indent}CALL "{shim_cmake_cmd}"{tail}')
                continue
        out_lines.append(line)
    return "\r\n".join(out_lines) + "\r\n"


def _write_bash_env(
    bash_env_path: str,
    script_path: str,
    real_cmake: str,
    marker_file: str,
    cache_path: str,
    linker_path: str,
    revision: str,
    target_ref: str,
    linker_flags: str = "",
    osx_arch: str = "",
    extra_cmake_args: list[str] | None = None,
    exit_on_ninja: bool = False,
) -> None:
    """Write a BASH_ENV hook that shims cmake, ninja, and git for upstream build scripts."""
    python_exe = shlex.quote(_to_bash_path(sys.executable))
    script_bash = shlex.quote(_to_bash_path(script_path))
    real_cmake_bash = shlex.quote(_to_bash_path(real_cmake))
    marker_bash = shlex.quote(_to_bash_path(marker_file))
    cache_q = shlex.quote(cache_path)
    linker_q = shlex.quote(linker_path)
    linker_flags_q = shlex.quote(linker_flags)
    osx_arch_q = shlex.quote(osx_arch)
    revision_q = shlex.quote(revision)
    ref_q = shlex.quote(target_ref)
    extra_cmake_lines = ""
    for extra_arg in extra_cmake_args or []:
        extra_cmake_lines += f"    --extra-cmake-arg={shlex.quote(extra_arg)} \\\n"

    ninja_action = "exit 0" if exit_on_ninja else "return 0"
    bash_shim = ""
    if exit_on_ninja:
        # Skip build-dependent packaging helpers during the configure-only pass:
        # prepare_appdir.sh returns 0 so trailing env scripts still run, while
        # make_appimage.sh exits 0 so vtest build_and_pack.sh skips its trailing mv.
        bash_shim = """
bash() {
  for arg in "$@"; do
    case "$arg" in
      *prepare_appdir.sh)
        echo "Skipping prepare_appdir.sh under FASTBuild configure shim: $*"
        return 0
        ;;
      *make_appimage.sh)
        echo "Skipping make_appimage.sh under FASTBuild configure shim: $*"
        exit 0
        ;;
    esac
  done
  command bash "$@"
}
"""

    content = f"""cmake() {{
  {python_exe} {script_bash} \\
    --mode shim-cmake \\
    --real-cmake {real_cmake_bash} \\
    --marker-file {marker_bash} \\
    --cache-path {cache_q} \\
    --linker {linker_q} \\
    --linker-flags={linker_flags_q} \\
    --osx-arch={osx_arch_q} \\
{extra_cmake_lines}    -- "$@"
}}

ninja() {{
  if [ "${{1:-}}" = "--version" ]; then
    echo "0.0.0-fastbuild-shim"
    return 0
  fi
  echo "Skipping ninja invocation under FASTBuild configure shim: $*"
  {ninja_action}
}}

git() {{
  if [ "${{1:-}}" = "rev-parse" ] && [ "${{2:-}}" = "--short=7" ] && [ "${{3:-}}" = "HEAD" ]; then
    printf '%s\\n' {revision_q}
    return 0
  fi
  if [ "${{1:-}}" = "rev-parse" ] && [ "${{2:-}}" = "--abbrev-ref" ] && [ "${{3:-}}" = "HEAD" ]; then
    printf '%s\\n' {ref_q}
    return 0
  fi
  command git "$@"
}}
{bash_shim}"""
    with open(bash_env_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


def _run_direct_fallback(
    repo_dir: str,
    real_cmake: str,
    build_number: str,
    revision: str,
    cache_path: str,
    linker_path: str,
    target: str = "windows_portable",
) -> int:
    """Fallback direct FASTBuild CMake configure when upstream build.bat is unavailable."""
    build_dir = os.path.join(repo_dir, "build.release")
    os.makedirs(build_dir, exist_ok=True)
    is_portable = target == "windows_portable"
    install_prefix = "../build.install/App/MuseScore" if is_portable else "../build.install"
    build_config = "app-portable" if is_portable else "app"
    cmd = [
        real_cmake,
        "..",
        "-G",
        "FASTBuild",
        "-DCMAKE_BUILD_TYPE=RelWithDebInfo",
        f"-DCMAKE_INSTALL_PREFIX={install_prefix}",
        f"-DMUSESCORE_BUILD_CONFIGURATION={build_config}",
        "-DMUSE_APP_BUILD_MODE=dev",
        f"-DCMAKE_BUILD_NUMBER={build_number}",
        f"-DMUSESCORE_REVISION={revision}",
        "-DMUE_RUN_LRELEASE=ON",
        "-DMUE_RUN_WINDEPLOYQT=ON",
        "-DMUSE_MODULE_UPDATE=ON",
        "-DMUE_DOWNLOAD_SOUNDFONT=ON",
        "-DMUSE_ENABLE_UNIT_TESTS=OFF",
        "-DMUSE_ENABLE_UNIT_TESTS_CODE_COVERAGE=OFF",
        "-DMUSE_MODULE_DIAGNOSTICS_CRASHPAD_CLIENT=OFF",
        "-DMUSE_MODULE_DIAGNOSTICS_CRASHREPORT_URL=",
        "-DMUSE_MODULE_GLOBAL_LOGGER_DEBUGLEVEL=OFF",
        "-DMUSE_MODULE_VST=ON",
        "-DMUSE_MODULE_NETWORK_WEBSOCKET=ON",
        "-DMUSE_MODULE_AUDIO_PIPEWIRE=OFF",
        "-DCMAKE_SKIP_RPATH=OFF",
        "-DCMAKE_UNITY_BUILD=OFF",
        "-DMUSE_COMPILE_USE_UNITY=ON",
        "-DMUSE_COMPILE_USE_PCH=OFF",
        "-DMUSE_COMPILE_USE_COMPILER_CACHE=OFF",
        "-DCMAKE_MSVC_DEBUG_INFORMATION_FORMAT=",
        f"-DCMAKE_FASTBUILD_CACHE_PATH={cache_path}",
        "-DCMAKE_FASTBUILD_USE_LIGHTCACHE=OFF",
        "-DCMAKE_FASTBUILD_DISABLE_OUTPUT_PRECHECK_EXEC=ON",
    ]
    if linker_path:
        cmd.append(f"-DCMAKE_LINKER={linker_path}")
        cmd.append("-DCMAKE_EXE_LINKER_FLAGS=/MANIFESTUAC:NO")
    print(
        f"Upstream build.bat not found; running direct FASTBuild CMake configure fallback ({target}).",
        flush=True,
    )
    res = subprocess.run(cmd, cwd=build_dir)
    return res.returncode


def cmd_shim_cmake(args: argparse.Namespace, forwarded: list[str]) -> int:
    """Intercept cmake calls from upstream scripts, rewriting configure invocations to FASTBuild."""
    if is_build_or_install_invocation(forwarded):
        joined = " ".join(forwarded)
        print(f"Skipping cmake build/install under FASTBuild configure shim: {joined}", flush=True)
        return 0
    if not is_configure_invocation(forwarded):
        res = subprocess.run([args.real_cmake, *forwarded])
        return res.returncode

    rewritten = rewrite_cmake_args(
        forwarded,
        cache_path=args.cache_path,
        linker_path=args.linker,
        linker_flags=args.linker_flags,
        osx_arch=args.osx_arch,
        extra_cmake_args=args.extra_cmake_arg,
    )
    print(f"FASTBuild configure (inherited from upstream): {' '.join(rewritten)}", flush=True)
    res = subprocess.run([args.real_cmake, *rewritten])
    if res.returncode == 0 and args.marker_file:
        with open(args.marker_file, "w", encoding="utf-8") as fh:
            json.dump({"args": rewritten, "cwd": os.getcwd()}, fh)
    return res.returncode


def _script_supports_flag(script_path: str, flag: str) -> bool:
    """Return True if the upstream CI build script file mentions flag."""
    if not script_path or not os.path.isfile(script_path):
        return False
    try:
        with open(script_path, "r", encoding="utf-8", errors="ignore") as fh:
            return flag in fh.read()
    except OSError:
        return False


def build_upstream_windows_cmd(
    target: str,
    build_number: str,
    repo_dir: str = "",
    script_path_override: str = "",
) -> list[str]:
    """Build the upstream buildscripts\\ci\\windows\\build.bat command line for a Windows target."""
    portable_flag = "ON" if target == "windows_portable" else "OFF"
    script_path = os.path.join(repo_dir, "buildscripts", "ci", "windows", "build.bat") if repo_dir else ""
    cmd = [
        "cmd",
        "/c",
        script_path_override or "buildscripts\\ci\\windows\\build.bat",
        "--portable",
        portable_flag,
        "-n",
        build_number,
    ]
    if not repo_dir or _script_supports_flag(script_path, "--build_mode"):
        cmd.extend(["--build_mode", "devel"])
    if not repo_dir or _script_supports_flag(script_path, "--debug_info"):
        cmd.extend(["--debug_info", "OFF"])
    return cmd


def build_upstream_linux_cmd(target: str, build_number: str, repo_dir: str = "") -> tuple[list[str], str]:
    """Build the upstream Linux CI script command line and expected build directory."""
    if target == "linux_x64":
        script_path = os.path.join(repo_dir, "buildscripts", "ci", "linux", "build.sh") if repo_dir else ""
        cmd = ["bash", "./buildscripts/ci/linux/build.sh", "-n", build_number]
        if not repo_dir or _script_supports_flag(script_path, "--build_mode"):
            cmd.extend(["--build_mode", "devel"])
        if repo_dir and _script_supports_flag(script_path, "--arch"):
            cmd.extend(["--arch", "x86_64"])
        cmd.append("--build-pipewire")
        if not repo_dir or _script_supports_flag(script_path, "--debug_info"):
            cmd.extend(["--debug_info", "OFF"])
        return (cmd, "build.release")
    if target == "utest":
        return (["bash", "./buildscripts/ci/linux/build_utest.sh"], "build.debug")
    if target == "vtest":
        return (["bash", "./buildscripts/ci/vtests/build_and_pack.sh"], "build.debug")
    raise ValueError(f"Unsupported Linux target: {target}")


def build_upstream_macos_cmd(target: str, build_number: str, repo_dir: str = "") -> tuple[list[str], str, str]:
    """Build the upstream macOS CI script command line, build dir, and single-arch override."""
    if target not in MACOS_TARGETS:
        raise ValueError(f"Unsupported macOS target: {target}")
    script_path = os.path.join(repo_dir, "buildscripts", "ci", "macos", "build.sh") if repo_dir else ""
    cmd = ["bash", "./buildscripts/ci/macos/build.sh", "-n", build_number]
    if not repo_dir or _script_supports_flag(script_path, "--build_mode"):
        cmd.extend(["--build_mode", "devel"])
    if not repo_dir or _script_supports_flag(script_path, "--debug_info"):
        cmd.extend(["--debug_info", "OFF"])
    return (cmd, "build.release", MACOS_TARGETS[target])


def cmd_configure(args: argparse.Namespace) -> int:
    """Run upstream build script under a FASTBuild configure shim."""
    repo_dir = os.path.abspath(args.repo_dir)
    real_cmake = args.real_cmake or shutil.which("cmake")
    if not real_cmake:
        print("::error::cmake executable not found on PATH", file=sys.stderr)
        return 1

    is_linux_target = args.target in LINUX_TARGETS
    is_macos_target = args.target in MACOS_TARGETS
    osx_arch = args.osx_arch
    extra_cmake_args = list(args.extra_cmake_arg or [])
    build_bat = ""
    if is_linux_target:
        cmd, expected_build_dir = build_upstream_linux_cmd(args.target, args.build_number, repo_dir=repo_dir)
        if args.target == "linux_x64" and "--debug_info" not in cmd:
            extra_cmake_args.extend(
                [
                    "-DCMAKE_C_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG",
                    "-DCMAKE_CXX_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG",
                ]
            )
    elif is_macos_target:
        cmd, expected_build_dir, default_arch = build_upstream_macos_cmd(
            args.target,
            args.build_number,
            repo_dir=repo_dir,
        )
        if not osx_arch:
            osx_arch = default_arch
        if "--debug_info" not in cmd:
            extra_cmake_args.extend(
                [
                    "-DCMAKE_C_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG",
                    "-DCMAKE_CXX_FLAGS_RELWITHDEBINFO=-O2 -DNDEBUG",
                ]
            )
    else:
        build_bat = os.path.join(repo_dir, "buildscripts", "ci", "windows", "build.bat")
        if not os.path.isfile(build_bat):
            return _run_direct_fallback(
                repo_dir=repo_dir,
                real_cmake=real_cmake,
                build_number=args.build_number,
                revision=args.revision,
                cache_path=args.cache_path,
                linker_path=args.linker,
                target=args.target,
            )
        cmd = build_upstream_windows_cmd(args.target, args.build_number, repo_dir=repo_dir)
        if "--debug_info" not in cmd:
            extra_cmake_args.append("-DCMAKE_MSVC_DEBUG_INFORMATION_FORMAT=")
        expected_build_dir = "build.release"

    with tempfile.TemporaryDirectory(prefix="fb-cmake-shim-") as tmp_dir:
        bash_env_path = os.path.join(tmp_dir, "bash_env.sh")
        marker_file = os.path.join(tmp_dir, "configure-ran.json")
        script_abs = os.path.abspath(__file__)
        _write_bash_env(
            bash_env_path=bash_env_path,
            script_path=script_abs,
            real_cmake=real_cmake,
            marker_file=marker_file,
            cache_path=args.cache_path,
            linker_path=args.linker,
            linker_flags=args.linker_flags,
            osx_arch=osx_arch,
            extra_cmake_args=extra_cmake_args,
            revision=args.revision,
            target_ref=args.target_ref,
            exit_on_ninja=is_linux_target or is_macos_target,
        )

        env = os.environ.copy()
        env["BASH_ENV"] = _to_bash_path(bash_env_path)
        env["CMAKE_GENERATOR"] = "FASTBuild"

        if is_linux_target or is_macos_target:
            shim_bin = os.path.join(tmp_dir, "bin")
            os.makedirs(shim_bin, exist_ok=True)
            _write_shim_cmake_posix(
                shim_path=os.path.join(shim_bin, "cmake"),
                script_path=script_abs,
                real_cmake=real_cmake,
                marker_file=marker_file,
                cache_path=args.cache_path,
                linker_path=args.linker,
                linker_flags=args.linker_flags,
                osx_arch=osx_arch,
                extra_cmake_args=extra_cmake_args,
            )
            env["PATH"] = shim_bin + os.pathsep + env.get("PATH", "")
        else:
            shim_cmake_cmd = os.path.join(tmp_dir, "shim_cmake.cmd")
            _write_shim_cmake_cmd(
                shim_path=shim_cmake_cmd,
                script_path=script_abs,
                real_cmake=real_cmake,
                marker_file=marker_file,
                cache_path=args.cache_path,
                linker_path=args.linker,
                linker_flags=args.linker_flags,
                osx_arch=osx_arch,
                extra_cmake_args=extra_cmake_args,
            )
            with open(build_bat, "r", encoding="utf-8", errors="replace") as fh:
                raw_bat = fh.read()
            skip_vs_setup = bool(env.get("VCINSTALLDIR") or env.get("VSCMD_VER"))
            filtered_bat = filter_windows_build_bat(raw_bat, shim_cmake_cmd=shim_cmake_cmd, skip_vs_setup=skip_vs_setup)
            if filtered_bat.replace("\r\n", "\n") != raw_bat.replace("\r\n", "\n"):
                tmp_build_bat = os.path.join(tmp_dir, "build_shim.bat")
                with open(tmp_build_bat, "w", encoding="utf-8", newline="") as fh:
                    fh.write(filtered_bat)
                cmd = build_upstream_windows_cmd(
                    args.target,
                    args.build_number,
                    repo_dir=repo_dir,
                    script_path_override=tmp_build_bat,
                )

        print(f"Running upstream build script under FASTBuild configure shim: {' '.join(cmd)}", flush=True)
        res = subprocess.run(cmd, cwd=repo_dir, env=env)
        if res.returncode != 0:
            print(f"::error::Upstream build script exited with code {res.returncode}", file=sys.stderr)
            return res.returncode

        bff_path = os.path.join(repo_dir, expected_build_dir, "fbuild.bff")
        if not os.path.isfile(marker_file) or not os.path.isfile(bff_path):
            print(
                f"::error::Upstream build script completed without producing {expected_build_dir}/fbuild.bff via FASTBuild shim",
                file=sys.stderr,
            )
            return 1

    return 0


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """Parse CLI arguments, splitting forwarded args after '--' for shim-cmake mode."""
    forwarded: list[str] = []
    if "--" in argv:
        split_idx = argv.index("--")
        own_argv = argv[:split_idx]
        forwarded = argv[split_idx + 1 :]
    else:
        own_argv = argv

    parser = argparse.ArgumentParser(description="Inherit upstream MuseScore CMake flags for FASTBuild.")
    parser.add_argument("--mode", required=True, choices=["configure", "shim-cmake"])
    parser.add_argument(
        "--target",
        default="windows_portable",
        choices=["windows_portable", "windows_x64", "linux_x64", "vtest", "utest", "macos_arm64", "macos_x64"],
    )
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--real-cmake", default="")
    parser.add_argument("--marker-file", default="")
    parser.add_argument("--build-number", default="")
    parser.add_argument("--revision", default="")
    parser.add_argument("--target-ref", default="main")
    parser.add_argument("--cache-path", default="D:/a/.fbuild-cache")
    parser.add_argument("--linker", default="")
    parser.add_argument("--linker-flags", default="")
    parser.add_argument("--osx-arch", default="")
    parser.add_argument("--extra-cmake-arg", action="append", default=[])
    return parser.parse_args(own_argv), forwarded


def main(argv: list[str] | None = None) -> int:
    args, forwarded = parse_args(sys.argv[1:] if argv is None else argv)
    if args.mode == "shim-cmake":
        return cmd_shim_cmake(args, forwarded)
    return cmd_configure(args)


if __name__ == "__main__":
    sys.exit(main())
