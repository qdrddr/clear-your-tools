"""CI workflows, Taskfile and dev/release scripts stay portable and least-privilege."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def _text(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _yaml(rel: str) -> dict[str, Any]:
    data = yaml.safe_load(_text(rel))
    assert isinstance(data, dict)
    return data


def _git_bash() -> str | None:
    """A real bash (Git Bash on Windows, never WSL's System32 launcher)."""
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base and (Path(base) / "Git" / "bin" / "bash.exe").is_file():
                return str(Path(base) / "Git" / "bin" / "bash.exe")
        found = shutil.which("bash")
        windir = os.environ.get("WINDIR", r"C:\Windows").lower()
        if found and not found.lower().startswith(windir) and "windowsapps" not in found.lower():
            return found
        return None
    return shutil.which("bash")


@pytest.mark.parametrize("workflow", ("ci.yml", "sdk-c-go.yml"))
def test_workflows_are_read_only_and_drop_checkout_token(workflow: str) -> None:
    data = _yaml(f".github/workflows/{workflow}")
    assert data["permissions"] == {"contents": "read"}
    for job in data["jobs"].values():
        for step in job["steps"]:
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


def test_ci_runs_python_tests_on_windows_macos_and_arm() -> None:
    job = _yaml(".github/workflows/ci.yml")["jobs"]["test-cross-platform"]
    runners = {leg["runner"]: leg for leg in job["strategy"]["matrix"]["include"]}
    assert {"ubuntu-24.04-arm", "macos-latest", "windows-latest", "windows-11-arm"} <= set(runners)
    # Known-failing legs are visible (experimental), POSIX legs are blocking.
    assert runners["macos-latest"]["experimental"] is False
    assert runners["ubuntu-24.04-arm"]["experimental"] is False
    assert job["defaults"]["run"]["shell"] == "bash"
    runs = " ".join(str(step.get("run", "")) for step in job["steps"])
    assert "pytest-category.sh unit" in runs
    assert "PYTHONUTF8:" not in _text(".github/workflows/ci.yml")


def test_ci_has_security_scans() -> None:
    steps = [
        str(step.get("run", ""))
        for step in _yaml(".github/workflows/ci.yml")["jobs"]["security"]["steps"]
    ]
    runs = " ".join(steps)
    assert "cargo deny" in runs
    for hook in ("detect-secrets", "actionlint"):
        assert hook in runs
    # The gitleaks prek hook only scans staged changes (a no-op in CI): run gitleaks directly.
    assert not any("prek run" in s and "gitleaks" in s for s in steps)
    gitleaks_step = next(s for s in steps if "zricethezav/gitleaks" in s)
    assert '}" dir --redact' in gitleaks_step


def test_gitattributes_normalizes_all_text_to_lf() -> None:
    lines = [ln.strip() for ln in _text(".gitattributes").splitlines()]
    rules = [ln for ln in lines if ln and not ln.startswith("#")]
    assert rules[0] == "* text=auto eol=lf"
    assert "*.cmd text eol=crlf" in rules
    assert "*.node binary" in rules


def test_taskfile_rtk_is_optional_and_path_is_platform_aware() -> None:
    data = _yaml("Taskfile.yml")
    assert "command -v rtk" in data["vars"]["RTK"]["sh"]
    path_tpl = data["env"]["PATH"]
    assert '{{if eq OS "windows"}}' in path_tpl
    assert ".venv/Scripts;" in path_tpl
    assert ".venv/bin:" in path_tpl
    for task in data["tasks"].values():
        for cmd in task.get("cmds", []):
            text = cmd if isinstance(cmd, str) else str(cmd.get("cmd", ""))
            assert not text.startswith("rtk "), text


def test_publish_scripts_fail_fast_and_do_not_glob_shared_dist() -> None:
    publish = _text("scripts/publish/publish.sh")
    assert "set -euo pipefail" in publish
    assert publish.index("--bootstrap-npm") < publish.index("npm publish")
    pypi = _text("scripts/publish/publish-pypi.sh")
    assert '"${DIST_DIR}"/*' not in pypi
    assert 'DIST_DIR="${ROOT}/dist"' not in pypi
    assert "mktemp -d" in pypi


def test_publish_bootstrap_npm_refuses_before_tagging(tmp_path: Path) -> None:
    bash = _git_bash()
    if bash is None:
        pytest.skip("bash not available")
    root = tmp_path / "repo"
    (root / "scripts" / "publish").mkdir(parents=True)
    (root / "sdk" / "typescript").mkdir(parents=True)
    (root / "pyproject.toml").write_text('version = "9.9.9"\n', encoding="utf-8")
    (root / "sdk" / "typescript" / "cyt-indexer-sdk.linux-x64-gnu.node").write_bytes(b"")
    script = root / "scripts" / "publish" / "publish.sh"
    script.write_text(_text("scripts/publish/publish.sh"), encoding="utf-8", newline="\n")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    calls = tmp_path / "calls.log"
    for tool in ("git", "oco", "npm"):
        stub = stubs / tool
        stub.write_text(
            f'#!/usr/bin/env bash\necho "{tool} $*" >>"$CALLS_LOG"\n',
            encoding="utf-8",
            newline="\n",
        )
        stub.chmod(0o755)
    proc = subprocess.run(
        [
            bash,
            "-c",
            # Git Bash needs /c/... in PATH (a C:/ entry would split on the drive colon).
            'stubs="$(cygpath -u "$1" 2>/dev/null || printf %s "$1")"; '
            'export PATH="$stubs:$PATH" CALLS_LOG="$2"; bash "$3" --bootstrap-npm',
            "_",
            stubs.as_posix(),
            calls.as_posix(),
            script.as_posix(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stderr
    assert "missing native bindings" in proc.stderr
    assert "cyt-indexer-sdk.win32-x64-msvc.node" in proc.stderr
    # Nothing was committed, tagged, pushed or published.
    assert not calls.exists() or calls.read_text(encoding="utf-8") == ""


def test_index_install_verifies_curl_installers() -> None:
    lib = _text("scripts/mcpc/lib/index-install.sh")
    assert 'curl -fsSL "$url" | bash' not in lib
    assert "/main/install" not in lib
    assert "sha256 mismatch" in lib
    # The codebase-memory installer otherwise fetches its binary from releases/latest.
    assert (
        "CBM_DOWNLOAD_URL=https://github.com/DeusData/codebase-memory-mcp/releases/download/v"
        in lib
    )


def test_setup_windows_prefers_git_bash_and_verifies_downloads() -> None:
    ps1 = _text("scripts/local/dev/setup-windows.ps1")
    assert "(Get-Command bash -ErrorAction SilentlyContinue).Source" not in ps1
    assert "rtk/releases/latest" not in ps1
    assert "Get-FileHash -Algorithm SHA256" in ps1
    assert "PROCESSOR_ARCHITECTURE" in ps1
    assert "Invoke-WebRequest -Uri 'https://" not in ps1


@pytest.mark.parametrize(
    ("major", "minor", "ok"),
    [(3, 2, False), (4, 3, False), (4, 4, True), (5, 2, True)],
)
def test_require_bash_guard(major: int, minor: int, ok: bool, tmp_path: Path) -> None:
    bash = _git_bash()
    if bash is None:
        pytest.skip("bash not available")
    # BASH_VERSINFO is read-only; exercise the guard logic against a stand-in array.
    guard = _text("scripts/lib/require-bash.sh").replace("BASH_VERSINFO", "FAKE_VERSINFO")
    script = tmp_path / "guard.sh"
    script.write_text(guard, encoding="utf-8", newline="\n")
    proc = subprocess.run(
        [
            bash,
            "-c",
            f'set -u; FAKE_VERSINFO=({major} {minor}); source "$1"; echo passed',
            "_",
            script.as_posix(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert (proc.returncode == 0) is ok, proc.stderr
    assert ("passed" in proc.stdout) is ok
    if not ok:
        assert "bash >= 4.4 is required" in proc.stderr


def test_real_bash_passes_require_bash_guard() -> None:
    bash = _git_bash()
    if bash is None:
        pytest.skip("bash not available")
    script = (REPO_ROOT / "scripts" / "lib" / "require-bash.sh").as_posix()
    proc = subprocess.run(
        [bash, "-c", 'source "$1" && echo ok', "_", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    if proc.returncode != 0 and "bash >= 4.4 is required" in proc.stderr:
        pytest.skip("host bash is older than 4.4 (stock macOS /bin/bash)")
    assert proc.returncode == 0, proc.stderr
