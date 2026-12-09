"""The shipped uv.sh / uv.ps1 fallback wrappers, run for real with a stub ``uv``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HOOK_DIR = Path(__file__).resolve().parents[2] / "cyt" / "hook"
UV_SH = HOOK_DIR / "uv.sh"
UV_PS1 = HOOK_DIR / "uv.ps1"
REPO_ROOT = HOOK_DIR.parents[2]

_SIDECAR = {"mode": "tool", "package": "pkg-x", "executable": "exe-y"}


def _git_bash_windows() -> str | None:
    """Git for Windows bash.exe (not the WSL launcher in System32)."""
    git = shutil.which("git")
    if git is None:
        return None
    for candidate in (
        Path(git).resolve().parents[1] / "bin" / "bash.exe",
        Path(git).resolve().parents[2] / "bin" / "bash.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _git_bash() -> str | None:
    if sys.platform == "win32":
        return _git_bash_windows()
    return shutil.which("bash")


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _install_wrapper(tmp_path: Path, source: Path) -> Path:
    """Copy *source* to an agent-style hooks dir (outside any checkout) with a sidecar."""
    target_dir = tmp_path / "home" / ".cursor" / "hooks" / "cyt"
    target_dir.mkdir(parents=True)
    target = target_dir / source.name
    target.write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))
    (target_dir / "cyt-invocation.json").write_text(json.dumps(_SIDECAR), encoding="utf-8")
    return target


def _write_sh_stub_uv(bin_dir: Path) -> None:
    """A POSIX ``uv`` that records its argv; ``uv run --no-project ... python`` runs Python."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = Path(sys.executable).as_posix()
    stub = bin_dir / "uv"
    stub.write_bytes(
        (
            "#!/bin/sh\n"
            'if [ "$1" = run ] && [ "$2" = --no-project ]; then\n'
            "  shift 4\n"
            f'  exec "{python}" "$@"\n'
            "fi\n"
            'printf "%s\\n" "$@" > "$FH_OUT"\n'
            'exit "${FH_EXIT:-0}"\n'
        ).encode(),
    )
    stub.chmod(0o755)


def _write_python_store_stubs(bin_dir: Path) -> None:
    """Stand-ins for the Microsoft Store aliases: they only print an install hint."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("python3", "python"):
        stub = bin_dir / name
        stub.write_bytes(b"#!/bin/sh\necho 'Python was not found' >&2\nexit 49\n")
        stub.chmod(0o755)


def _recorded_args(out: Path) -> list[str]:
    return out.read_text(encoding="utf-8").splitlines()


# --- uv.sh -------------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="builds a POSIX PATH from symlinks")
def test_uv_sh_reads_sidecar_without_any_python_on_path(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    script = _install_wrapper(tmp_path, UV_SH)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("bash", "dirname", "grep"):
        found = shutil.which(name)
        assert found is not None, name
        (tools / name).symlink_to(found)
    stubs = tmp_path / "stubs"
    _write_sh_stub_uv(stubs)
    out = tmp_path / "out.txt"
    env = {"PATH": f"{stubs}{os.pathsep}{tools}", "FH_OUT": str(out), "HOME": str(tmp_path)}
    result = subprocess.run(
        [bash, str(script), "hook", "cursor"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _recorded_args(out) == ["tool", "run", "--from", "pkg-x", "exe-y", "hook", "cursor"]


def _run_uv_sh(tmp_path: Path, *args: str, **extra_env: str) -> tuple[int, Path, str]:
    bash = _git_bash()
    if bash is None:
        pytest.skip("bash (Git Bash on Windows) not installed")
    script = _install_wrapper(tmp_path, UV_SH)
    store = tmp_path / "WindowsApps"
    _write_python_store_stubs(store)
    stubs = tmp_path / "stubs"
    _write_sh_stub_uv(stubs)
    out = tmp_path / "out.txt"
    env = {
        **os.environ,
        "PATH": os.pathsep.join([str(store), str(stubs), os.environ.get("PATH", "")]),
        "FH_OUT": str(out),
    }
    env.pop("CYT_WORKSPACE", None)
    env.pop("CYT_DEV_REPO", None)
    env.update(extra_env)
    result = subprocess.run(
        [bash, str(script), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, out, result.stderr


def test_uv_sh_skips_store_python_aliases_and_propagates_exit_code(tmp_path: Path) -> None:
    code, out, stderr = _run_uv_sh(tmp_path, "hook", "cursor", FH_EXIT="5")
    assert code == 5, stderr
    assert "Python was not found" not in stderr
    assert _recorded_args(out) == ["tool", "run", "--from", "pkg-x", "exe-y", "hook", "cursor"]


def test_uv_sh_dev_repo_env_wins_over_tool_sidecar(tmp_path: Path) -> None:
    dev_repo = tmp_path / "dev repo"
    dev_repo.mkdir()
    code, out, stderr = _run_uv_sh(tmp_path, "hook", "cursor", CYT_DEV_REPO=str(dev_repo))
    assert code == 0, stderr
    args = _recorded_args(out)
    assert args[:2] == ["run", "--directory"]
    assert Path(args[2]).name == "dev repo"
    assert args[3:] == ["src/cyt/cli/app.py", "hook", "cursor"]


# --- uv.ps1 ------------------------------------------------------------------------------


def _write_ps_stub_uv(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        (bin_dir / "uv.cmd").write_bytes(
            b'@echo off\r\n>"%FH_OUT%" echo %*\r\nexit /b %FH_EXIT%\r\n',
        )
        return
    stub = bin_dir / "uv"
    stub.write_bytes(b'#!/bin/sh\necho "$*" > "$FH_OUT"\nexit "${FH_EXIT:-0}"\n')
    stub.chmod(0o755)


def _run_uv_ps1(
    tmp_path: Path,
    *args: str,
    with_uv: bool = True,
    **extra_env: str,
) -> tuple[int, Path, str]:
    powershell = _powershell()
    if powershell is None:
        pytest.skip("PowerShell not installed")
    script = _install_wrapper(tmp_path, UV_PS1)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    if with_uv:
        _write_ps_stub_uv(stubs)
    path_dirs = [str(stubs)]
    if sys.platform == "win32":
        path_dirs.append(str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"))
    else:
        path_dirs.append(str(Path(powershell).resolve().parent))
    out = tmp_path / "out.txt"
    env = {**os.environ, "PATH": os.pathsep.join(path_dirs), "FH_OUT": str(out), "FH_EXIT": "0"}
    env.pop("CYT_WORKSPACE", None)
    env.pop("CYT_DEV_REPO", None)
    env.update(extra_env)
    result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *args,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return result.returncode, out, result.stderr


def test_uv_ps1_exits_127_when_uv_is_missing(tmp_path: Path) -> None:
    code, out, stderr = _run_uv_ps1(tmp_path, "hook", "cursor", with_uv=False)
    assert code == 127, stderr
    assert "uv not found" in stderr
    assert not out.exists()


def test_uv_ps1_forwards_common_parameter_names_and_exit_code(tmp_path: Path) -> None:
    code, out, stderr = _run_uv_ps1(tmp_path, "hook", "cursor", "-Verbose", "-d", FH_EXIT="4")
    assert code == 4, stderr
    recorded = out.read_text(encoding="utf-8").split()
    assert recorded == [
        "tool",
        "run",
        "--from",
        "pkg-x",
        "exe-y",
        "hook",
        "cursor",
        "-Verbose",
        "-d",
    ]


def test_uv_ps1_dev_repo_env_wins_over_tool_sidecar(tmp_path: Path) -> None:
    dev_repo = tmp_path / "devrepo"
    dev_repo.mkdir()
    code, out, stderr = _run_uv_ps1(tmp_path, "hook", "cursor", CYT_DEV_REPO=str(dev_repo))
    assert code == 0, stderr
    recorded = out.read_text(encoding="utf-8").split()
    assert recorded[:2] == ["run", "--directory"]
    assert Path(recorded[2]).name == "devrepo"
    assert recorded[3:] == ["src/cyt/cli/app.py", "hook", "cursor"]


def test_uv_ps1_is_a_simple_script() -> None:
    """A param() block with [Parameter()] would make PowerShell take -Verbose/-Debug itself."""
    text = UV_PS1.read_text(encoding="utf-8").replace("\r\n", "\n")
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    assert not any(line.lstrip().startswith("[Parameter(") for line in code)
    assert not any(line.startswith("param(") for line in code)
    assert "\n\n\n" not in text


# --- executable bits ---------------------------------------------------------------------


@pytest.mark.parametrize("rel", ["src/cyt/hook/uv.sh", "scripts/cyt-uv.sh"])
def test_shell_wrappers_are_tracked_as_executable(rel: str) -> None:
    git = shutil.which("git")
    if git is None or not (REPO_ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    result = subprocess.run(
        [git, "ls-files", "-s", "--", rel],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        pytest.skip("file not tracked")
    assert result.stdout.split()[0] == "100755"


def test_dev_wrapper_runs_uv_sh_through_bash() -> None:
    """Works even when a checkout dropped the executable bit (e.g. a Windows clone)."""
    text = (REPO_ROOT / "scripts" / "cyt-uv.sh").read_text(encoding="utf-8")
    assert 'exec bash "$(cd ' in text
