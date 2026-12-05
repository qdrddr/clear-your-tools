"""SQLite persistence for per-project tool example memory."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cyt.common.paths import is_default_user_cyt_db, is_ephemeral_workspace_path
from cyt.tool_examples.flatten import FlattenedExample, flatten_args
from cyt.tool_examples.hash_utils import content_hash
from cyt.tool_examples.identity import is_valid_tool_example_identity

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_example_project (
    project_id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_path TEXT NOT NULL UNIQUE,
    created_ms INTEGER NOT NULL,
    last_seen_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_input_schema (
    schema_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES tool_example_project(project_id),
    mcp_server TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    schema_json TEXT NOT NULL,
    input_json TEXT NOT NULL,
    schema_hash TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    first_seen_ms INTEGER NOT NULL,
    last_seen_ms INTEGER NOT NULL,
    UNIQUE(project_id, mcp_server, tool_name, schema_hash, input_hash)
);

CREATE TABLE IF NOT EXISTS tool_example (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    schema_id INTEGER NOT NULL REFERENCES tool_input_schema(schema_id) ON DELETE CASCADE,
    json_path TEXT NOT NULL,
    value TEXT NOT NULL,
    value_type TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    success_count INTEGER NOT NULL DEFAULT 1,
    UNIQUE(schema_id, json_path, value)
);

CREATE INDEX IF NOT EXISTS idx_tool_input_schema_lookup
    ON tool_input_schema(project_id, mcp_server, tool_name, last_seen_ms DESC);

CREATE INDEX IF NOT EXISTS idx_tool_example_lookup
    ON tool_example(schema_id, json_path, timestamp_ms DESC);
"""


def _require_lastrowid(cur: sqlite3.Cursor) -> int:
    lastrowid = cur.lastrowid
    if lastrowid is None:
        raise RuntimeError("SQLite INSERT did not return lastrowid")
    return int(lastrowid)


@dataclass(frozen=True)
class ToolCapture:
    schema_id: int
    project_id: int
    mcp_server: str
    tool_name: str
    schema_json: dict[str, Any]
    input_json: dict[str, Any]
    schema_hash: str
    input_hash: str
    first_seen_ms: int
    last_seen_ms: int


@dataclass(frozen=True)
class ToolExampleRow:
    schema_id: int
    json_path: str
    value: str
    value_type: str
    timestamp_ms: int
    success_count: int = 1


_DB_FILE_MODE = 0o600


def _ensure_owner_only_db_file(db_path: str) -> None:
    """Create the examples DB ``0600`` (or tighten an existing one) on POSIX.

    The DB holds real tool-call arguments. SQLite gives its journal file the same mode
    as the database. On Windows mode bits carry no ACL meaning: the file inherits the
    ACL of its directory, which under the user profile (``~/.config/cyt``) is
    owner/SYSTEM/Administrators only.
    """
    if os.name == "nt" or db_path == ":memory:" or db_path.startswith("file:"):
        return
    try:
        fd = os.open(db_path, os.O_RDWR | os.O_CREAT, _DB_FILE_MODE)
        os.close(fd)
        if stat.S_IMODE(os.stat(db_path).st_mode) & 0o077:
            os.chmod(db_path, _DB_FILE_MODE)
    except OSError as exc:
        logger.debug("could not restrict permissions on %s: %s", db_path, exc)


class ToolExamplesStore:
    def __init__(self, db_path: str) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._lock = threading.RLock()
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        _ensure_owner_only_db_file(self._db_path)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=TRUNCATE")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._ensure_schema()

    @classmethod
    def open(cls, db_path: str) -> ToolExamplesStore:
        store = cls(db_path)
        if is_default_user_cyt_db(db_path, "tool_examples.db"):
            store.purge_ephemeral_projects()
            store.purge_invalid_identity_schemas()
            server_keys = store._server_keys_for_identity_purge()
            if server_keys:
                store.purge_misparsed_identity_schemas(server_keys)
            store.purge_orphan_examples()
        return store

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _server_keys_for_identity_purge(self) -> list[str]:
        """Collect MCP server keys for every git project row in this database."""
        from cyt_mcp.config import load_known_mcp_server_keys_for_projects

        with self._lock:
            rows = self._conn.execute(
                "SELECT root_path FROM tool_example_project",
            ).fetchall()
        project_roots: list[str | Path] = [Path(str(row[0])) for row in rows if str(row[0]).strip()]
        return load_known_mcp_server_keys_for_projects(project_roots)

    def _table_has_column(self, table: str, column: str) -> bool:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(str(row[1]) == column for row in rows)

    def _ensure_schema(self) -> None:
        with self._lock:
            version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if version >= _SCHEMA_VERSION:
                self._conn.executescript(_SCHEMA)
                self._conn.commit()
                return
            self._conn.executescript(_SCHEMA)
            if version < 2 and self._table_has_column("tool_example", "value"):
                if not self._table_has_column("tool_example", "success_count"):
                    self._conn.execute(
                        "ALTER TABLE tool_example ADD COLUMN success_count INTEGER NOT NULL DEFAULT 1",
                    )
            self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            self._conn.commit()

    def purge_ephemeral_projects(self) -> int:
        """Delete tool-example rows for pytest/macOS temp workspace roots."""
        removed = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT project_id, root_path FROM tool_example_project",
            ).fetchall()
            for project_id, root_path in rows:
                if not is_ephemeral_workspace_path(str(root_path)):
                    continue
                pid = int(project_id)
                self._conn.execute(
                    "DELETE FROM tool_input_schema WHERE project_id = ?",
                    (pid,),
                )
                self._conn.execute(
                    "DELETE FROM tool_example_project WHERE project_id = ?",
                    (pid,),
                )
                removed += 1
            self._conn.commit()
        return removed

    def purge_invalid_identity_schemas(self) -> int:
        """Delete schema rows with unknown/empty mcp_server or tool_name."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tool_input_schema "
                "WHERE trim(mcp_server) = '' OR lower(trim(mcp_server)) = 'unknown' "
                "OR trim(tool_name) = '' OR lower(trim(tool_name)) = 'unknown'",
            )
            self._conn.commit()
            return int(cur.rowcount)

    def purge_misparsed_identity_schemas(self, server_keys: list[str]) -> int:
        """Delete schema rows whose (mcp_server, tool_name) fails wire-name validation."""
        from cyt_mcp.tool_identity import is_canonical_schema_identity

        removed = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT schema_id, mcp_server, tool_name FROM tool_input_schema",
            ).fetchall()
            for schema_id, mcp_server, tool_name in rows:
                if is_canonical_schema_identity(str(mcp_server), str(tool_name), server_keys):
                    continue
                self._conn.execute(
                    "DELETE FROM tool_input_schema WHERE schema_id = ?",
                    (int(schema_id),),
                )
                removed += 1
            self._conn.commit()
        return removed

    def purge_orphan_examples(self) -> int:
        """Delete tool_example rows whose schema_id no longer exists."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tool_example "
                "WHERE schema_id NOT IN (SELECT schema_id FROM tool_input_schema)",
            )
            self._conn.commit()
            return int(cur.rowcount)

    def get_or_create_project(self, root_path: str) -> int:
        canonical = str(Path(root_path).expanduser().resolve())
        now_ms = int(time.time() * 1000)
        with self._lock:
            row = self._conn.execute(
                "SELECT project_id FROM tool_example_project WHERE root_path = ?",
                (canonical,),
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    "UPDATE tool_example_project SET last_seen_ms = ? WHERE project_id = ?",
                    (now_ms, row[0]),
                )
                self._conn.commit()
                return int(row[0])
            cur = self._conn.execute(
                "INSERT INTO tool_example_project(root_path, created_ms, last_seen_ms) VALUES (?, ?, ?)",
                (canonical, now_ms, now_ms),
            )
            self._conn.commit()
            return _require_lastrowid(cur)

    def upsert_capture(
        self,
        project_id: int,
        mcp_server: str,
        tool_name: str,
        schema: dict[str, Any],
        args: dict[str, Any],
        *,
        flattened: list[FlattenedExample] | None = None,
    ) -> int:
        if not is_valid_tool_example_identity(mcp_server, tool_name):
            raise ValueError(
                f"invalid tool example identity: mcp_server={mcp_server!r}, tool_name={tool_name!r}",
            )
        now_ms = int(time.time() * 1000)
        schema_hash = content_hash(schema)
        input_hash = content_hash(args)
        schema_text = json.dumps(schema, separators=(",", ":"), ensure_ascii=False)
        input_text = json.dumps(args, separators=(",", ":"), ensure_ascii=False)
        with self._lock:
            row = self._conn.execute(
                "SELECT schema_id FROM tool_input_schema "
                "WHERE project_id = ? AND mcp_server = ? AND tool_name = ? "
                "AND schema_hash = ? AND input_hash = ?",
                (project_id, mcp_server, tool_name, schema_hash, input_hash),
            ).fetchone()
            if row is not None:
                schema_id = int(row[0])
                self._conn.execute(
                    "UPDATE tool_input_schema SET last_seen_ms = ? WHERE schema_id = ?",
                    (now_ms, schema_id),
                )
            else:
                cur = self._conn.execute(
                    "INSERT INTO tool_input_schema("
                    "project_id, mcp_server, tool_name, schema_json, input_json, "
                    "schema_hash, input_hash, first_seen_ms, last_seen_ms"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        project_id,
                        mcp_server,
                        tool_name,
                        schema_text,
                        input_text,
                        schema_hash,
                        input_hash,
                        now_ms,
                        now_ms,
                    ),
                )
                schema_id = _require_lastrowid(cur)
            pairs = flattened if flattened is not None else flatten_args(args)
            for item in pairs:
                self._conn.execute(
                    "INSERT INTO tool_example("
                    "schema_id, json_path, value, value_type, timestamp_ms, success_count"
                    ") VALUES (?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT(schema_id, json_path, value) DO UPDATE SET "
                    "timestamp_ms = excluded.timestamp_ms, "
                    "success_count = success_count + 1",
                    (schema_id, item.json_path, item.value, item.value_type, now_ms),
                )
            self._conn.commit()
            return schema_id

    def get_capture(self, schema_id: int) -> ToolCapture | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT schema_id, project_id, mcp_server, tool_name, schema_json, input_json, "
                "schema_hash, input_hash, first_seen_ms, last_seen_ms "
                "FROM tool_input_schema WHERE schema_id = ?",
                (schema_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_capture(row)

    def list_captures(
        self,
        project_id: int,
        mcp_server: str,
        tool_name: str,
        *,
        schema_hash: str | None = None,
        limit: int = 50,
    ) -> list[ToolCapture]:
        query = (
            "SELECT schema_id, project_id, mcp_server, tool_name, schema_json, input_json, "
            "schema_hash, input_hash, first_seen_ms, last_seen_ms "
            "FROM tool_input_schema WHERE project_id = ? AND mcp_server = ? AND tool_name = ?"
        )
        params: list[Any] = [project_id, mcp_server, tool_name]
        if schema_hash is not None:
            query += " AND schema_hash = ?"
            params.append(schema_hash)
        query += " ORDER BY last_seen_ms DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_capture(row) for row in rows]

    def list_examples_for_path(
        self,
        schema_ids: list[int],
        json_path: str,
        *,
        limit: int = 20,
    ) -> list[ToolExampleRow]:
        if not schema_ids:
            return []
        placeholders = ",".join("?" for _ in schema_ids)
        query = (
            f"SELECT schema_id, json_path, value, value_type, timestamp_ms, success_count "
            f"FROM tool_example WHERE schema_id IN ({placeholders}) AND json_path = ? "
            f"ORDER BY timestamp_ms DESC LIMIT ?"
        )
        params: list[Any] = [*schema_ids, json_path, limit]
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_example(row) for row in rows]

    def list_aggregated_examples_for_path(
        self,
        schema_ids: list[int],
        json_path: str,
        *,
        limit: int = 20,
    ) -> list[ToolExampleRow]:
        """Aggregate distinct values across schema_ids, summing success_count."""
        if not schema_ids:
            return []
        placeholders = ",".join("?" for _ in schema_ids)
        query = (
            f"SELECT MIN(schema_id), ?, value, MIN(value_type), "
            f"MAX(timestamp_ms), SUM(success_count) "
            f"FROM tool_example WHERE schema_id IN ({placeholders}) AND json_path = ? "
            f"GROUP BY value "
            f"ORDER BY SUM(success_count) DESC, MAX(timestamp_ms) DESC LIMIT ?"
        )
        params: list[Any] = [json_path, *schema_ids, json_path, limit]
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_example(row) for row in rows]

    def list_examples_for_paths(
        self,
        schema_ids: list[int],
        json_paths: list[str],
        *,
        limit_per_path: int = 20,
    ) -> dict[str, list[ToolExampleRow]]:
        return {
            path: self.list_examples_for_path(schema_ids, path, limit=limit_per_path)
            for path in json_paths
        }

    def record_examples(
        self,
        schema_id: int,
        flattened_pairs: list[FlattenedExample],
    ) -> None:
        """Upsert flattened example rows for a capture (internal API)."""
        now_ms = int(time.time() * 1000)
        with self._lock:
            for item in flattened_pairs:
                self._conn.execute(
                    "INSERT INTO tool_example("
                    "schema_id, json_path, value, value_type, timestamp_ms, success_count"
                    ") VALUES (?, ?, ?, ?, ?, 1) "
                    "ON CONFLICT(schema_id, json_path, value) DO UPDATE SET "
                    "timestamp_ms = excluded.timestamp_ms, "
                    "success_count = success_count + 1",
                    (schema_id, item.json_path, item.value, item.value_type, now_ms),
                )
            self._conn.commit()

    def prune_stale_examples(
        self,
        *,
        cutoff_ms: int,
        min_per_path: int,
        min_historical_per_path: int = 0,
    ) -> int:
        """Delete stale example rows while preserving recent and historical floors."""
        removed = 0
        with self._lock:
            paths = self._conn.execute(
                "SELECT DISTINCT schema_id, json_path FROM tool_example",
            ).fetchall()
            for schema_id, json_path in paths:
                rows = self._conn.execute(
                    "SELECT id, timestamp_ms FROM tool_example "
                    "WHERE schema_id = ? AND json_path = ? "
                    "ORDER BY timestamp_ms DESC",
                    (schema_id, json_path),
                ).fetchall()
                if len(rows) <= min_per_path:
                    continue
                stale = [row for row in rows if int(row[1]) < cutoff_ms]
                if not stale:
                    continue
                keep_historical = min(min_historical_per_path, len(stale))
                historical_ids = (
                    {int(row[0]) for row in stale[-keep_historical:]}
                    if keep_historical > 0
                    else set()
                )
                recent_ids = {int(row[0]) for row in rows if int(row[1]) >= cutoff_ms}
                protected = recent_ids | historical_ids
                max_deletable = max(0, len(rows) - min_per_path)
                delete_ids: list[int] = []
                for row in stale:
                    row_id = int(row[0])
                    if row_id in protected:
                        continue
                    if len(delete_ids) >= max_deletable:
                        break
                    delete_ids.append(row_id)
                for row_id in delete_ids:
                    self._conn.execute("DELETE FROM tool_example WHERE id = ?", (row_id,))
                    removed += 1
            self._conn.commit()
        return removed

    def enforce_example_path_limit(self, *, max_per_path: int, min_per_path: int) -> int:
        """Keep at most max_per_path distinct values per (schema_id, json_path)."""
        removed = 0
        with self._lock:
            paths = self._conn.execute(
                "SELECT DISTINCT schema_id, json_path FROM tool_example",
            ).fetchall()
            for schema_id, json_path in paths:
                count = self._conn.execute(
                    "SELECT COUNT(*) FROM tool_example WHERE schema_id = ? AND json_path = ?",
                    (schema_id, json_path),
                ).fetchone()[0]
                total = int(count)
                if total <= max_per_path:
                    continue
                to_delete = total - max(max_per_path, min_per_path)
                rows = self._conn.execute(
                    "SELECT id FROM tool_example WHERE schema_id = ? AND json_path = ? "
                    "ORDER BY success_count ASC, timestamp_ms ASC LIMIT ?",
                    (schema_id, json_path, to_delete),
                ).fetchall()
                for (row_id,) in rows:
                    self._conn.execute("DELETE FROM tool_example WHERE id = ?", (row_id,))
                    removed += 1
            self._conn.commit()
        return removed

    def count_stale_examples(
        self,
        *,
        cutoff_ms: int,
        min_per_path: int,
        min_historical_per_path: int = 0,
    ) -> int:
        total = 0
        with self._lock:
            paths = self._conn.execute(
                "SELECT DISTINCT schema_id, json_path FROM tool_example",
            ).fetchall()
            for schema_id, json_path in paths:
                rows = self._conn.execute(
                    "SELECT id, timestamp_ms FROM tool_example "
                    "WHERE schema_id = ? AND json_path = ? "
                    "ORDER BY timestamp_ms DESC",
                    (schema_id, json_path),
                ).fetchall()
                if len(rows) <= min_per_path:
                    continue
                stale = [row for row in rows if int(row[1]) < cutoff_ms]
                if not stale:
                    continue
                keep_historical = min(min_historical_per_path, len(stale))
                historical_ids = (
                    {int(row[0]) for row in stale[-keep_historical:]}
                    if keep_historical > 0
                    else set()
                )
                recent_ids = {int(row[0]) for row in rows if int(row[1]) >= cutoff_ms}
                protected = recent_ids | historical_ids
                max_deletable = max(0, len(rows) - min_per_path)
                delete_count = 0
                for row in stale:
                    if int(row[0]) in protected:
                        continue
                    if delete_count >= max_deletable:
                        break
                    delete_count += 1
                total += delete_count
        return total

    def count_capture_retention_removable(
        self,
        *,
        max_captures: int,
        min_captures: int,
        min_per_schema_hash: int = 1,
    ) -> int:
        total = 0
        with self._lock:
            groups = self._conn.execute(
                "SELECT project_id, mcp_server, tool_name, COUNT(*) "
                "FROM tool_input_schema GROUP BY project_id, mcp_server, tool_name",
            ).fetchall()
            for project_id, mcp_server, tool_name, count in groups:
                rows = self._conn.execute(
                    "SELECT schema_id, schema_hash, last_seen_ms FROM tool_input_schema "
                    "WHERE project_id = ? AND mcp_server = ? AND tool_name = ? "
                    "ORDER BY last_seen_ms DESC",
                    (project_id, mcp_server, tool_name),
                ).fetchall()
                protected: set[int] = set()
                by_hash: dict[str, list[tuple[int, int]]] = {}
                for schema_id, schema_hash, last_seen_ms in rows:
                    by_hash.setdefault(str(schema_hash), []).append(
                        (int(schema_id), int(last_seen_ms)),
                    )
                for hash_rows in by_hash.values():
                    hash_rows.sort(key=lambda item: item[1], reverse=True)
                    for schema_id, _last_seen in hash_rows[: max(min_per_schema_hash, 1)]:
                        protected.add(schema_id)
                target = max(max_captures, min_captures)
                total_count = int(count)
                if total_count <= target:
                    continue
                evict_candidates = sorted(
                    (
                        (int(last_seen_ms), int(schema_id))
                        for schema_id, _schema_hash, last_seen_ms in rows
                        if int(schema_id) not in protected
                    ),
                    key=lambda item: item[0],
                )
                total += min(len(evict_candidates), total_count - target)
        return total

    def enforce_capture_retention(
        self,
        *,
        max_captures: int,
        min_captures: int,
        min_per_schema_hash: int = 1,
    ) -> int:
        """Cap captures per tool while preserving schema_hash diversity."""
        removed = 0
        with self._lock:
            groups = self._conn.execute(
                "SELECT project_id, mcp_server, tool_name, COUNT(*) "
                "FROM tool_input_schema GROUP BY project_id, mcp_server, tool_name",
            ).fetchall()
            for project_id, mcp_server, tool_name, count in groups:
                rows = self._conn.execute(
                    "SELECT schema_id, schema_hash, last_seen_ms FROM tool_input_schema "
                    "WHERE project_id = ? AND mcp_server = ? AND tool_name = ? "
                    "ORDER BY last_seen_ms DESC",
                    (project_id, mcp_server, tool_name),
                ).fetchall()
                protected: set[int] = set()
                by_hash: dict[str, list[tuple[int, int]]] = {}
                for schema_id, schema_hash, last_seen_ms in rows:
                    by_hash.setdefault(str(schema_hash), []).append(
                        (int(schema_id), int(last_seen_ms)),
                    )
                for hash_rows in by_hash.values():
                    hash_rows.sort(key=lambda item: item[1], reverse=True)
                    for schema_id, _last_seen in hash_rows[: max(min_per_schema_hash, 1)]:
                        protected.add(schema_id)

                total = int(count)
                target = max(max_captures, min_captures)
                if total <= target:
                    continue
                evict_candidates = [
                    (int(schema_id), int(last_seen_ms))
                    for schema_id, _schema_hash, last_seen_ms in rows
                    if int(schema_id) not in protected
                ]
                evict_candidates.sort(key=lambda item: item[1])
                to_delete = total - target
                for schema_id, _last_seen in evict_candidates[:to_delete]:
                    self._conn.execute(
                        "DELETE FROM tool_input_schema WHERE schema_id = ?",
                        (schema_id,),
                    )
                    removed += 1
            self._conn.commit()
        return removed

    def vacuum(self) -> None:
        """Rebuild the database file and reclaim space freed by deletes."""
        with self._lock:
            self._conn.execute("VACUUM")

    def cleanup_orphan_example_paths(self) -> None:
        from cyt.tool_examples.maintenance import valid_paths_for_capture

        with self._lock:
            captures = self._conn.execute(
                "SELECT schema_id, schema_json, input_json FROM tool_input_schema",
            ).fetchall()
            for schema_id, schema_text, input_text in captures:
                try:
                    schema = json.loads(schema_text)
                    args = json.loads(input_text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(schema, dict) or not isinstance(args, dict):
                    continue
                valid = valid_paths_for_capture(schema, args)
                rows = self._conn.execute(
                    "SELECT id, json_path FROM tool_example WHERE schema_id = ?",
                    (schema_id,),
                ).fetchall()
                for row_id, json_path in rows:
                    if str(json_path) not in valid:
                        self._conn.execute(
                            "DELETE FROM tool_example WHERE id = ?",
                            (row_id,),
                        )
            self._conn.commit()

    @staticmethod
    def _row_to_example(row: tuple[Any, ...]) -> ToolExampleRow:
        if len(row) < 5:
            raise ValueError(f"tool_example row has {len(row)} columns, expected at least 5")
        success_count = int(row[5]) if len(row) > 5 else 1
        return ToolExampleRow(
            schema_id=int(row[0]),
            json_path=str(row[1]),
            value=str(row[2]),
            value_type=str(row[3]),
            timestamp_ms=int(row[4]),
            success_count=success_count,
        )

    @staticmethod
    def _row_to_capture(row: tuple[Any, ...]) -> ToolCapture:
        schema_json = json.loads(str(row[4]))
        input_json = json.loads(str(row[5]))
        return ToolCapture(
            schema_id=int(row[0]),
            project_id=int(row[1]),
            mcp_server=str(row[2]),
            tool_name=str(row[3]),
            schema_json=schema_json if isinstance(schema_json, dict) else {},
            input_json=input_json if isinstance(input_json, dict) else {},
            schema_hash=str(row[6]),
            input_hash=str(row[7]),
            first_seen_ms=int(row[8]),
            last_seen_ms=int(row[9]),
        )
