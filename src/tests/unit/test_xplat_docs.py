"""Docs stay in sync with code: relative links resolve, documented defaults match defaults.yaml."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS = ("README.md", "CONFIG.md", "EXECUTOR.md", "CURSOR-HOOK.md", "CHANGELOG.md")
DEFAULTS_YAML = REPO_ROOT / "src" / "cyt" / "config" / "defaults.yaml"

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_FENCE_RE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)


def _read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def _defaults() -> dict[str, Any]:
    data = yaml.safe_load(DEFAULTS_YAML.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _relative_targets(text: str) -> list[str]:
    body = _FENCE_RE.sub("", text)
    out: list[str] = []
    for target in _LINK_RE.findall(body):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith(("#", "~")):
            continue
        out.append(target.split("#", 1)[0])
    return [t for t in out if t]


@pytest.mark.parametrize("doc", DOCS)
def test_relative_links_resolve(doc: str) -> None:
    missing = [
        t
        for t in _relative_targets(_read(doc))
        if not (REPO_ROOT / doc).parent.joinpath(t).exists()
    ]
    assert missing == [], f"{doc} links to missing files: {missing}"


def test_documented_tool_pipeline_default_matches_defaults_yaml() -> None:
    sequence = _defaults()["tools"]["sequence"]
    assert sequence == ["bm25"]
    config_md = _read("CONFIG.md")
    assert "Default pipeline is **`bm25` only**" in config_md
    assert "(default: `rerank`" not in config_md


def test_documented_hook_tools_from_default_matches_defaults_yaml() -> None:
    tools_from = _defaults()["tools"]["hook"]["tools_from"]
    assert tools_from == ["cyt_mcp"]
    assert "default is `[cyt_mcp]` only" in _read("EXECUTOR.md")


def test_cursor_hook_doc_uses_current_names_and_paths() -> None:
    from cyt_client.mcp_entry import CYT_MCP_USER_SERVER_KEY, CYT_MCP_WORKSPACE_SERVER_KEY
    from cyt_client.rules_file import RULES_REL_PATH

    text = _read("CURSOR-HOOK.md")
    assert RULES_REL_PATH.as_posix() in text
    assert "cyt-indexer.mdc" not in text
    assert f"`{CYT_MCP_USER_SERVER_KEY}`" in text
    assert f"`{CYT_MCP_WORKSPACE_SERVER_KEY}`" in text
    assert "cyt-mcp-workspace" not in text
    assert ".cursor/cyt/" not in text


@pytest.mark.parametrize("doc", ("README.md", "CONFIG.md"))
def test_proxy_urls_use_ipv4_loopback(doc: str) -> None:
    # The proxy binds 127.0.0.1 only; "localhost" may resolve to ::1 first (Windows).
    from cyt.proxy.cli_impl import LOCAL_SERVE_HOST

    assert LOCAL_SERVE_HOST == "127.0.0.1"
    text = _read(doc)
    assert "localhost:8834" not in text
    assert "localhost:${PORT}" not in text
    assert "localhost:<port>" not in text


def test_readme_has_no_global_npm_zlib_install() -> None:
    assert "npm install -g zlib" not in _read("README.md")
