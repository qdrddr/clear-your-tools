"""Docs, repo attributes and dev wrappers stay in sync with the code (round-2 docs/scripts)."""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS = (
    "README.md",
    "CONFIG.md",
    "DEV.md",
    "EXECUTOR.md",
    "CURSOR-HOOK.md",
    "TOOL-HALLUCINATION-GATE.md",
    "debug/README.md",
)

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_ENV_ROW_RE = re.compile(r"^\| `(CYT_[A-Z0-9_]+?)(?:\*|=[^`]*)?`", re.MULTILINE)


def _read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def _github_slug(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(doc: str) -> set[str]:
    body = _FENCE_RE.sub("", _read(doc))
    seen: dict[str, int] = {}
    anchors: set[str] = set()
    for heading in _HEADING_RE.findall(body):
        slug = _github_slug(heading)
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _links(doc: str) -> list[str]:
    return _LINK_RE.findall(_FENCE_RE.sub("", _read(doc)))


def _is_external(target: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target)) or target.startswith("~")


@pytest.mark.parametrize("doc", DOCS)
def test_relative_links_and_anchors_resolve(doc: str) -> None:
    base = (REPO_ROOT / doc).parent
    problems: list[str] = []
    for target in _links(doc):
        if _is_external(target):
            continue
        path_part, _, anchor = target.partition("#")
        resolved = base.joinpath(path_part) if path_part else REPO_ROOT / doc
        if not resolved.exists():
            problems.append(target)
            continue
        if anchor and resolved.suffix.lower() == ".md":
            rel = resolved.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
            if anchor not in _anchors(rel):
                problems.append(target)
    assert problems == [], f"{doc} has broken links: {problems}"


def test_debug_readme_matches_proxy_code() -> None:
    from cyt.proxy.cli_impl import LOCAL_SERVE_HOST
    from cyt.proxy.transport import DEBUG_JSON_MAX_BYTES, reverse_debug_log_path

    text = _read("debug/README.md")
    assert LOCAL_SERVE_HOST == "127.0.0.1"
    assert "localhost:8834" not in text
    assert "scripts/proxy.sh" not in text
    assert "../scripts/cyt-indexer-cli.sh" not in text
    assert "anthropic.log" not in text
    assert reverse_debug_log_path("anthropic").name in text
    assert DEBUG_JSON_MAX_BYTES == 32 * 1024 * 1024
    assert "32 MiB" in text
    defaults = yaml.safe_load(_read("src/cyt/config/defaults.yaml"))
    assert f"default `{defaults['network']['proxy']['reverse']['debug_log_dir']}`" in text


def test_gate_doc_uses_canonical_keys_and_paths() -> None:
    from cyt_client.mcp_entry import CYT_MCP_USER_SERVER_KEY, CYT_MCP_WORKSPACE_SERVER_KEY

    text = _read("TOOL-HALLUCINATION-GATE.md")
    for stale in ("pruning:\n", "pruning.inject_via", ".cursor/cyt/", "cyt-mcp-workspace"):
        assert stale not in text, stale
    assert "mcp-aggregator.yaml" not in text
    assert CYT_MCP_USER_SERVER_KEY in text
    assert CYT_MCP_WORKSPACE_SERVER_KEY in text
    assert "hallucination_gate:" in text
    assert "CYT_HOOK_DEBUG=1" in text
    assert "--debug" in text


def test_cyt_hook_debug_env_is_read_by_cyt_client() -> None:
    # The docs promise CYT_HOOK_DEBUG=1 behaves like --debug.
    source = _read("src/cyt_client/cli.py")
    assert '"CYT_HOOK_DEBUG"' in source


def test_documented_env_vars_exist_in_code() -> None:
    names = set(_ENV_ROW_RE.findall(_read("CONFIG.md")))
    assert {"CYT_LOAD_CWD_CONFIG", "CYT_LOAD_CWD_ENV", "CYT_MCP_WORKSPACE_TRUST"} <= names
    sources = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for pkg in ("cyt", "cyt_mcp", "cyt_client")
        for path in (REPO_ROOT / "src" / pkg).rglob("*.py")
    )
    missing = sorted(name for name in names if name not in sources)
    assert missing == [], f"CONFIG.md documents unknown variables: {missing}"


def test_gitattributes_line_ending_rules() -> None:
    lines = {line.strip() for line in _read(".gitattributes").splitlines()}
    for rule in (
        "*.sh text eol=lf",
        "*.bash text eol=lf",
        "*.ps1 text eol=crlf",
        "*.cmd text eol=crlf",
        "*.bat text eol=crlf",
    ):
        assert rule in lines, rule


def test_cyt_uv_ps1_forwards_automatic_args() -> None:
    text = (REPO_ROOT / "scripts" / "cyt-uv.ps1").read_text(encoding="utf-8")
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    ).lower()
    assert "param(" not in code
    assert "[parameter(" not in code
    assert "$args" not in code.replace("@args", "")
    assert "& $wrapper @args" in text
    assert "exit $LASTEXITCODE" in text


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


@pytest.mark.skipif(_powershell() is None, reason="PowerShell not installed")
def test_cyt_uv_ps1_passes_common_parameters_and_exit_code(tmp_path: Path) -> None:
    # Without a param() block -Verbose / -d / -ErrorAction reach cyt instead of PowerShell.
    shell = _powershell()
    assert shell is not None
    scripts = tmp_path / "scripts"
    hook = tmp_path / "src" / "cyt" / "hook"
    scripts.mkdir()
    hook.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "scripts" / "cyt-uv.ps1", scripts / "cyt-uv.ps1")
    (hook / "uv.ps1").write_text(
        'Write-Output ("ARGS=" + ($args -join "|"))\r\nexit 7\r\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(scripts / "cyt-uv.ps1"),
            "hook",
            "cursor",
            "-Verbose",
            "-d",
            "-ErrorAction",
            "x",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert "ARGS=hook|cursor|-Verbose|-d|-ErrorAction|x" in proc.stdout, proc.stderr
    assert proc.returncode == 7


def test_pre_commit_ruff_rev_matches_pyproject_pin() -> None:
    pyproject = tomllib.loads(_read("pyproject.toml"))
    pins = [
        dep
        for group in pyproject.get("dependency-groups", {}).values()
        for dep in group
        if isinstance(dep, str) and dep.startswith("ruff==")
    ]
    pins += [
        dep
        for deps in pyproject.get("project", {}).get("optional-dependencies", {}).values()
        for dep in deps
        if dep.startswith("ruff==")
    ]
    assert pins, "ruff pin not found in pyproject.toml"
    version = pins[0].split("==", 1)[1]
    config = yaml.safe_load(_read(".pre-commit-config.yaml"))
    revs = [
        repo["rev"]
        for repo in config["repos"]
        if repo.get("repo") == "https://github.com/astral-sh/ruff-pre-commit"
    ]
    assert revs == [f"v{version}"]


_SOURCED_LIBS = frozenset(
    {
        "scripts/legal/lib/common.sh",
        "scripts/lib/chunk-worktree.sh",
        "scripts/lib/shorten-paths.sh",
        "scripts/lib/require-bash.sh",
        "scripts/local/dev/helpers.sh",
        "scripts/pre-commit-hooks/activate-venv.sh",
        "scripts/pre-commit-hooks/go-sdk-tools.sh",
        "scripts/pre-commit-hooks/prek-progress.sh",
    },
)


def _git_index_modes() -> dict[str, str]:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git not available")
    proc = subprocess.run(
        [git, "-C", str(REPO_ROOT), "ls-files", "-s", "--", "*.sh"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        pytest.skip("not a git checkout")
    modes: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        meta, _, path = line.partition("\t")
        modes[path] = meta.split()[0]
    return modes


def test_shell_entrypoints_are_executable_in_index() -> None:
    # Mode bits live in the git index, so this holds on Windows checkouts too.
    not_executable = []
    for path, mode in _git_index_modes().items():
        if path in _SOURCED_LIBS or path.startswith(("sdk/rust/", "vendor/")):
            continue
        file = REPO_ROOT / path
        if not file.is_file():
            continue
        with file.open("rb") as handle:
            if handle.read(2) != b"#!":
                continue
        if mode != "100755":
            not_executable.append(path)
    assert not_executable == []
