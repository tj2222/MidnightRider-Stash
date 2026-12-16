"""SQLite-backed cache and incremental sync state for stashbox queries."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 4
_SQLITE_PARAM_CHUNK = 500


def get_default_cache_path() -> Path:
    """Return the default persistent SQLite cache path inside the plugin directory."""
    return Path(__file__).resolve().parent / ".cache" / "stashbox_cache.sqlite"


def parse_iso_timestamp(ts: str) -> datetime:
    """Parse an RFC3339 / ISO-8601 timestamp string and normalize it to UTC."""
    normalized = f"{ts[:-1]}+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(frozen=True)
class EntitySyncState:
    """Sync state tracked per (endpoint, entity_type, entity_id)."""

    entity_id: str
    synced_up_to: str
    checked_at: float
    full_synced_at: float


def _chunked(values: list[str], size: int = _SQLITE_PARAM_CHUNK) -> list[list[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


def _extract_scene_entities(scene: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract unique (entity_type, entity_id) pairs referenced by a scene."""
    entities: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for appearance in scene.get("performers") or []:
        performer = appearance.get("performer") if isinstance(appearance, dict) else None
        pid = performer.get("id") if isinstance(performer, dict) else None
        if pid and ("performer", pid) not in seen:
            pair = ("performer", pid)
            seen.add(pair)
            entities.append(pair)

    studio = scene.get("studio")
    sid = studio.get("id") if isinstance(studio, dict) else None
    if sid and ("studio", sid) not in seen:
        pair = ("studio", sid)
        seen.add(pair)
        entities.append(pair)

    for tag in scene.get("tags") or []:
        tid = tag.get("id") if isinstance(tag, dict) else None
        if tid and ("tag", tid) not in seen:
            pair = ("tag", tid)
            seen.add(pair)
            entities.append(pair)

    return entities


class StashboxCache:
    """Persistent SQLite cache for stashbox scenes, sync watermarks, and metadata."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA cache_size=-32000")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._init_schema()

    def _init_schema(self) -> None:
        current_version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if current_version != SCHEMA_VERSION:
            with self._conn:
                if current_version not in (0, 1, 2, 3):
                    for table in (
                        "local_scene_fingerprints",
                        "scene_entities",
                        "scenes",
                        "entity_sync",
                        "metadata_cache",
                    ):
                        self._conn.execute(f"DROP TABLE IF EXISTS {table}")
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scenes (
                        endpoint TEXT NOT NULL,
                        scene_id TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        data_json TEXT NOT NULL,
                        PRIMARY KEY (endpoint, scene_id)
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scene_entities (
                        endpoint TEXT NOT NULL,
                        entity_type TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        scene_id TEXT NOT NULL,
                        PRIMARY KEY (endpoint, entity_type, entity_id, scene_id)
                    )
                    """
                )
                self._conn.execute("DROP INDEX IF EXISTS idx_scene_entities_lookup")
                self._conn.execute("DROP INDEX IF EXISTS idx_scene_entities_scene")
                self._conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_scene_entities_scene_cov
                    ON scene_entities (endpoint, scene_id, entity_type, entity_id)
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS entity_sync (
                        endpoint TEXT NOT NULL,
                        entity_type TEXT NOT NULL,
                        entity_id TEXT NOT NULL,
                        synced_up_to TEXT NOT NULL,
                        checked_at REAL NOT NULL,
                        full_synced_at REAL NOT NULL,
                        PRIMARY KEY (endpoint, entity_type, entity_id)
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS metadata_cache (
                        endpoint TEXT NOT NULL,
                        category TEXT NOT NULL,
                        cache_key TEXT NOT NULL,
                        value_json TEXT NOT NULL,
                        cached_at REAL NOT NULL,
                        PRIMARY KEY (endpoint, category, cache_key)
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS local_scene_fingerprints (
                        endpoint TEXT NOT NULL,
                        scene_id TEXT NOT NULL,
                        algorithm TEXT NOT NULL,
                        hash TEXT NOT NULL,
                        duration INTEGER,
                        PRIMARY KEY (endpoint, scene_id, algorithm, hash)
                    )
                    """
                )
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StashboxCache:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def clear(self) -> None:
        """Delete all cached scenes, sync states, metadata, and local fingerprints."""
        with self._conn:
            self._conn.execute("DELETE FROM scene_entities")
            self._conn.execute("DELETE FROM scenes")
            self._conn.execute("DELETE FROM entity_sync")
            self._conn.execute("DELETE FROM metadata_cache")
            self._conn.execute("DELETE FROM local_scene_fingerprints")

    def get_entity_sync_states(
        self, endpoint: str, entity_type: str, entity_ids: list[str]
    ) -> dict[str, EntitySyncState]:
        if not entity_ids:
            return {}
        states: dict[str, EntitySyncState] = {}
        for chunk in _chunked(list(dict.fromkeys(entity_ids))):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"""
                SELECT entity_id, synced_up_to, checked_at, full_synced_at
                FROM entity_sync
                WHERE endpoint = ? AND entity_type = ? AND entity_id IN ({placeholders})
                """,
                [endpoint, entity_type, *chunk],
            ).fetchall()
            for row in rows:
                states[row["entity_id"]] = EntitySyncState(
                    entity_id=row["entity_id"],
                    synced_up_to=row["synced_up_to"],
                    checked_at=row["checked_at"],
                    full_synced_at=row["full_synced_at"],
                )
        return states

    def get_all_tracked_entities(self, endpoint: str) -> dict[str, set[str]]:
        tracked: dict[str, set[str]] = {"performer": set(), "studio": set(), "tag": set()}
        rows = self._conn.execute(
            "SELECT entity_type, entity_id FROM entity_sync WHERE endpoint = ?",
            (endpoint,),
        ).fetchall()
        for row in rows:
            tracked.setdefault(row["entity_type"], set()).add(row["entity_id"])
        return tracked

    def get_existing_scene_ids(self, endpoint: str, scene_ids: list[str]) -> set[str]:
        if not scene_ids:
            return set()
        existing: set[str] = set()
        for chunk in _chunked(list(dict.fromkeys(scene_ids))):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"""
                SELECT scene_id FROM scenes
                WHERE endpoint = ? AND scene_id IN ({placeholders})
                """,
                [endpoint, *chunk],
            ).fetchall()
            existing.update(row["scene_id"] for row in rows)
        return existing

    def _upsert_scenes_tx(self, endpoint: str, scenes: list[dict[str, Any]]) -> None:
        deduped_scenes: list[tuple[str, str, dict[str, Any]]] = []
        seen_scene_ids: set[str] = set()

        for scene in scenes:
            scene_id = scene.get("id")
            if not scene_id or scene_id in seen_scene_ids:
                continue
            seen_scene_ids.add(scene_id)
            updated_at = scene.get("updated") or ""
            deduped_scenes.append((scene_id, updated_at, scene))

        if not deduped_scenes:
            return

        existing_updated: dict[str, str] = {}
        for chunk in _chunked([sid for sid, _, _ in deduped_scenes]):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"""
                SELECT scene_id, updated_at
                FROM scenes
                WHERE endpoint = ? AND scene_id IN ({placeholders})
                """,
                [endpoint, *chunk],
            ).fetchall()
            for row in rows:
                existing_updated[row["scene_id"]] = row["updated_at"]

        scene_rows: list[tuple[str, str, str, str]] = []
        updated_existing_scene_ids: list[str] = []
        entity_rows: list[tuple[str, str, str, str]] = []

        for scene_id, updated_at, scene in deduped_scenes:
            prev_updated = existing_updated.get(scene_id)
            if prev_updated is not None and updated_at and prev_updated == updated_at:
                continue
            data_json = json.dumps(scene, separators=(",", ":"))
            scene_rows.append((endpoint, scene_id, updated_at, data_json))
            if prev_updated is not None:
                updated_existing_scene_ids.append(scene_id)
            for etype, eid in _extract_scene_entities(scene):
                entity_rows.append((endpoint, etype, eid, scene_id))

        if not scene_rows:
            return

        self._conn.executemany(
            """
            INSERT OR REPLACE INTO scenes (endpoint, scene_id, updated_at, data_json)
            VALUES (?, ?, ?, ?)
            """,
            scene_rows,
        )
        for chunk in _chunked(updated_existing_scene_ids):
            placeholders = ",".join("?" for _ in chunk)
            self._conn.execute(
                f"""
                DELETE FROM scene_entities
                WHERE endpoint = ? AND scene_id IN ({placeholders})
                """,
                [endpoint, *chunk],
            )
        if entity_rows:
            entity_rows.sort()
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO scene_entities (endpoint, entity_type, entity_id, scene_id)
                VALUES (?, ?, ?, ?)
                """,
                entity_rows,
            )

    def replace_entities_scenes(
        self,
        endpoint: str,
        entity_type: str,
        entity_ids: list[str],
        scenes: list[dict[str, Any]],
        synced_up_to: str,
        now: float,
    ) -> None:
        """Replace cached scene associations for full-synced entities and prune orphaned scenes."""
        unique_ids = list(dict.fromkeys(entity_ids))
        if not unique_ids:
            return

        unique_id_set = set(unique_ids)
        new_scene_ids: set[str] = set()
        new_pairs: set[tuple[str, str]] = set()
        for scene in scenes:
            sid = scene.get("id")
            if not sid:
                continue
            new_scene_ids.add(sid)
            for etype, eid in _extract_scene_entities(scene):
                if etype == entity_type and eid in unique_id_set:
                    new_pairs.add((eid, sid))

        with self._conn:
            old_pairs: set[tuple[str, str]] = set()
            old_scene_ids: set[str] = set()
            for chunk in _chunked(unique_ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT entity_id, scene_id
                    FROM scene_entities
                    WHERE endpoint = ? AND entity_type = ? AND entity_id IN ({placeholders})
                    """,
                    [endpoint, entity_type, *chunk],
                ).fetchall()
                for row in rows:
                    eid = row["entity_id"]
                    sid = row["scene_id"]
                    old_pairs.add((eid, sid))
                    old_scene_ids.add(sid)

            removed_pairs = sorted(old_pairs - new_pairs)
            if removed_pairs:
                self._conn.executemany(
                    """
                    DELETE FROM scene_entities
                    WHERE endpoint = ? AND entity_type = ? AND entity_id = ? AND scene_id = ?
                    """,
                    [(endpoint, entity_type, eid, sid) for eid, sid in removed_pairs],
                )

            self._conn.executemany(
                """
                INSERT OR REPLACE INTO entity_sync
                    (endpoint, entity_type, entity_id, synced_up_to, checked_at, full_synced_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(endpoint, entity_type, eid, synced_up_to, now, now) for eid in unique_ids],
            )
            self._upsert_scenes_tx(endpoint, scenes)

            missing_pairs = sorted(new_pairs - old_pairs)
            if missing_pairs:
                self._conn.executemany(
                    """
                    INSERT OR IGNORE INTO scene_entities (endpoint, entity_type, entity_id, scene_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    [(endpoint, entity_type, eid, sid) for eid, sid in missing_pairs],
                )
            candidate_orphans = list(old_scene_ids - new_scene_ids)
            for chunk in _chunked(candidate_orphans):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"""
                    DELETE FROM scenes
                    WHERE endpoint = ?
                      AND scene_id IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1
                          FROM scene_entities se
                          JOIN entity_sync es
                            ON es.endpoint = se.endpoint
                           AND es.entity_type = se.entity_type
                           AND es.entity_id = se.entity_id
                          WHERE se.endpoint = scenes.endpoint
                            AND se.scene_id = scenes.scene_id
                      )
                    """,
                    [endpoint, *chunk],
                )
                self._conn.execute(
                    f"""
                    DELETE FROM scene_entities
                    WHERE endpoint = ?
                      AND scene_id IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1 FROM scenes s
                          WHERE s.endpoint = scene_entities.endpoint
                            AND s.scene_id = scene_entities.scene_id
                      )
                    """,
                    [endpoint, *chunk],
                )

    def apply_delta_scenes(
        self,
        endpoint: str,
        entity_type: str,
        entity_ids: list[str],
        scenes: list[dict[str, Any]],
        new_watermark: str | None,
        now: float,
    ) -> None:
        """Upsert delta scenes and advance watermarks/checked_at for the queried entities."""
        unique_ids = list(dict.fromkeys(entity_ids))
        if not unique_ids:
            return

        new_dt = parse_iso_timestamp(new_watermark) if new_watermark else None
        existing_states = self.get_entity_sync_states(endpoint, entity_type, unique_ids)

        with self._conn:
            self._upsert_scenes_tx(endpoint, scenes)
            for eid in unique_ids:
                prev = existing_states.get(eid)
                prev_wm = prev.synced_up_to if prev else ""
                updated_wm = prev_wm
                if new_watermark and new_dt is not None:
                    if not prev_wm or new_dt > parse_iso_timestamp(prev_wm):
                        updated_wm = new_watermark
                full_synced_at = prev.full_synced_at if prev else now
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO entity_sync
                        (endpoint, entity_type, entity_id, synced_up_to, checked_at, full_synced_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (endpoint, entity_type, eid, updated_wm, now, full_synced_at),
                )

    def apply_global_update(
        self,
        endpoint: str,
        relevant_scenes: list[dict[str, Any]],
        oldest_on_page: str | None,
        newest_on_page: str | None,
        fully_covered: bool,
        full_resync_ttl: float,
        now: float,
    ) -> set[tuple[str, str]]:
        """Upsert globally-fetched relevant scenes and advance all covered entity watermarks."""
        oldest_dt = parse_iso_timestamp(oldest_on_page) if oldest_on_page else None
        newest_dt = parse_iso_timestamp(newest_on_page) if newest_on_page else None
        covered: set[tuple[str, str]] = set()

        with self._conn:
            self._upsert_scenes_tx(endpoint, relevant_scenes)
            rows = self._conn.execute(
                """
                SELECT entity_type, entity_id, synced_up_to, full_synced_at
                FROM entity_sync
                WHERE endpoint = ?
                """,
                (endpoint,),
            ).fetchall()

            updates: list[tuple[str, float, str, str, str]] = []
            for row in rows:
                if (now - row["full_synced_at"]) >= full_resync_ttl:
                    continue
                prev_wm = row["synced_up_to"]
                is_covered = fully_covered or (
                    oldest_dt is not None and bool(prev_wm) and oldest_dt <= parse_iso_timestamp(prev_wm)
                )
                if not is_covered:
                    continue

                updated_wm = prev_wm
                if newest_on_page and newest_dt is not None:
                    if not prev_wm or newest_dt > parse_iso_timestamp(prev_wm):
                        updated_wm = newest_on_page

                etype = row["entity_type"]
                eid = row["entity_id"]
                covered.add((etype, eid))
                updates.append((updated_wm, now, endpoint, etype, eid))

            if updates:
                self._conn.executemany(
                    """
                    UPDATE entity_sync
                    SET synced_up_to = ?, checked_at = ?
                    WHERE endpoint = ? AND entity_type = ? AND entity_id = ?
                    """,
                    updates,
                )

        return covered

    def get_scenes_for_entities(
        self,
        endpoint: str,
        entity_type: str,
        entity_ids: list[str],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        unique_ids = list(dict.fromkeys(entity_ids))
        result: dict[str, list[dict[str, Any]]] = {eid: [] for eid in unique_ids}
        if not unique_ids:
            return result

        entity_to_scene_ids: dict[str, list[str]] = {eid: [] for eid in unique_ids}
        needed_scene_ids: set[str] = set()
        parsed_scenes: dict[str, dict[str, Any]] = {}

        cur = self._conn.cursor()
        cur.row_factory = None
        try:
            for chunk in _chunked(unique_ids):
                placeholders = ",".join("?" for _ in chunk)
                cur.execute(
                    f"""
                    SELECT entity_id, scene_id
                    FROM scene_entities
                    WHERE endpoint = ? AND entity_type = ? AND entity_id IN ({placeholders})
                    """,
                    [endpoint, entity_type, *chunk],
                )
                for eid, sid in cur:
                    entity_to_scene_ids[eid].append(sid)
                    needed_scene_ids.add(sid)

            if not needed_scene_ids:
                return result

            target_count = len(needed_scene_ids)
            total_scenes = cur.execute(
                "SELECT COUNT(*) FROM scenes WHERE endpoint = ?",
                (endpoint,),
            ).fetchone()[0]
            use_sequential_scan = target_count >= 1000 or (
                total_scenes > 0 and target_count * 10 >= total_scenes
            )

            parsed_count = 0
            if use_sequential_scan:
                # Unary '+' disables the endpoint/scene_id primary-key index so SQLite
                # reads scenes sequentially by rowid instead of seeking across pages.
                cur.execute(
                    "SELECT scene_id, data_json FROM scenes WHERE +endpoint = ?",
                    (endpoint,),
                )
                for sid, data_json in cur:
                    if sid not in needed_scene_ids:
                        continue
                    parsed_scenes[sid] = json.loads(data_json)
                    parsed_count += 1
                    if on_progress is not None and parsed_count % 1000 == 0:
                        on_progress(parsed_count, target_count)
                    if parsed_count >= target_count:
                        break
            else:
                for chunk in _chunked(sorted(needed_scene_ids)):
                    placeholders = ",".join("?" for _ in chunk)
                    cur.execute(
                        f"SELECT scene_id, data_json FROM scenes WHERE endpoint = ? AND scene_id IN ({placeholders})",
                        [endpoint, *chunk],
                    )
                    for sid, data_json in cur:
                        parsed_scenes[sid] = json.loads(data_json)
                        parsed_count += 1
                        if on_progress is not None and parsed_count % 1000 == 0:
                            on_progress(parsed_count, target_count)
        finally:
            cur.close()

        for eid in unique_ids:
            sids = entity_to_scene_ids[eid]
            if sids:
                result[eid] = [
                    parsed_scenes[sid] for sid in sids if sid in parsed_scenes
                ]

        return result

    def get_metadata(
        self,
        endpoint: str,
        category: str,
        cache_key: str,
        ttl_seconds: float | None,
        now: float = 0.0,
    ) -> tuple[bool, Any]:
        row = self._conn.execute(
            """
            SELECT value_json, cached_at
            FROM metadata_cache
            WHERE endpoint = ? AND category = ? AND cache_key = ?
            """,
            (endpoint, category, cache_key),
        ).fetchone()
        if row is None:
            return False, None
        if ttl_seconds is not None and (now - row["cached_at"]) >= ttl_seconds:
            return False, None
        try:
            return True, json.loads(row["value_json"])
        except json.JSONDecodeError:
            return False, None

    def set_metadata(
        self, endpoint: str, category: str, cache_key: str, value: Any, now: float
    ) -> None:
        value_json = json.dumps(value, separators=(",", ":"))
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO metadata_cache
                    (endpoint, category, cache_key, value_json, cached_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (endpoint, category, cache_key, value_json, now),
            )

    def invalidate_metadata_by_value(
        self, endpoint: str, category: str, target_id: str
    ) -> None:
        rows = self._conn.execute(
            """
            SELECT cache_key, value_json
            FROM metadata_cache
            WHERE endpoint = ? AND category = ?
            """,
            (endpoint, category),
        ).fetchall()
        keys_to_delete: list[str] = []
        for row in rows:
            try:
                value = json.loads(row["value_json"])
            except json.JSONDecodeError:
                keys_to_delete.append(row["cache_key"])
                continue
            if value == target_id or (
                isinstance(value, list)
                and any(isinstance(item, dict) and item.get("id") == target_id for item in value)
            ):
                keys_to_delete.append(row["cache_key"])

        if keys_to_delete:
            with self._conn:
                for chunk in _chunked(keys_to_delete):
                    placeholders = ",".join("?" for _ in chunk)
                    self._conn.execute(
                        f"""
                        DELETE FROM metadata_cache
                        WHERE endpoint = ? AND category = ? AND cache_key IN ({placeholders})
                        """,
                        [endpoint, category, *chunk],
                    )

    def clear_local_scene_fingerprints(self, endpoint: str) -> None:
        """Delete cached local scene fingerprints and watermark for `endpoint`."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM local_scene_fingerprints WHERE endpoint = ?",
                (endpoint,),
            )
            self._conn.execute(
                "DELETE FROM metadata_cache WHERE endpoint = ? AND category = ?",
                (endpoint, "local_fingerprints"),
            )

    def insert_local_scene_fingerprints(
        self,
        endpoint: str,
        rows: list[tuple[str, str, str, int | None]],
    ) -> None:
        """Insert a batch of (scene_id, algorithm, hash, duration) rows for `endpoint`."""
        if not rows:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO local_scene_fingerprints
                    (endpoint, scene_id, algorithm, hash, duration)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(endpoint, sid, alg, h, dur) for sid, alg, h, dur in rows],
            )

    def replace_local_scene_fingerprints(
        self,
        endpoint: str,
        rows: list[tuple[str, str, str, int | None]],
    ) -> None:
        """Replace all cached local scene fingerprints for `endpoint` atomically."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM local_scene_fingerprints WHERE endpoint = ?",
                (endpoint,),
            )
            if rows:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO local_scene_fingerprints
                        (endpoint, scene_id, algorithm, hash, duration)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [(endpoint, sid, alg, h, dur) for sid, alg, h, dur in rows],
                )

    def upsert_and_delete_local_scene_fingerprints(
        self,
        endpoint: str,
        upserts: list[tuple[str, str, str, int | None]],
        delete_scene_ids: list[str],
    ) -> None:
        """Replace fingerprints for updated local scenes and remove matched/deleted ones."""
        affected_ids = sorted(set(delete_scene_ids) | {sid for sid, _, _, _ in upserts})
        if not affected_ids and not upserts:
            return
        with self._conn:
            for chunk in _chunked(affected_ids):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"""
                    DELETE FROM local_scene_fingerprints
                    WHERE endpoint = ? AND scene_id IN ({placeholders})
                    """,
                    [endpoint, *chunk],
                )
            if upserts:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO local_scene_fingerprints
                        (endpoint, scene_id, algorithm, hash, duration)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [(endpoint, sid, alg, h, dur) for sid, alg, h, dur in upserts],
                )

    def iter_local_scene_fingerprints(
        self, endpoint: str
    ) -> Iterator[tuple[str, str, str, int | None]]:
        """Yield (scene_id, algorithm, hash, duration) tuples for `endpoint` sequentially."""
        cur = self._conn.cursor()
        cur.row_factory = None
        try:
            # Unary '+' disables the primary-key index so SQLite reads sequentially by rowid.
            cur.execute(
                """
                SELECT scene_id, algorithm, hash, duration
                FROM local_scene_fingerprints
                WHERE +endpoint = ?
                """,
                (endpoint,),
            )
            for row in cur:
                yield row[0], row[1], row[2], row[3]
        finally:
            cur.close()
