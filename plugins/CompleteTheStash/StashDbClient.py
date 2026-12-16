"""StashDB GraphQL client with rate limiting, retries, batching, and incremental SQLite cache."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import requests
import stashapi.log as logger

from constants import (
    CACHE_COOLDOWN_SECONDS,
    CACHE_FULL_RESYNC_SECONDS,
    CACHE_GLOBAL_OPTIMISTIC_WINDOW_SECONDS,
    CACHE_METADATA_TTL_SECONDS,
    CACHE_TAG_CATALOG_COOLDOWN_SECONDS,
    MAX_RETRIES,
    PROGRESS_LOG_INTERVAL_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    STASHDB_MAX_REQUESTS_PER_MINUTE,
    STASHDB_MULTI_ID_CHUNK_SIZE,
    STASHDB_RATE_LIMIT_WINDOW_SECONDS,
    STASHDB_SCENES_PER_PAGE,
    STASHDB_TAGS_PER_PAGE,
    USER_AGENT,
)
from graphql_queries import FIND_PERFORMER_QUERY, FIND_STUDIO_QUERY
from RateLimiter import SlidingWindowRateLimiter
from StashboxCache import StashboxCache, parse_iso_timestamp
from StashboxClient import StashboxClient

_ENTITY_FILTER_KEY = {
    "performer": "performers",
    "studio": "studios",
    "tag": "tags",
}


def _chunks(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _deduplicate_scenes(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for scene in scenes:
        scene_id = scene.get("id")
        if scene_id and scene_id not in seen:
            seen.add(scene_id)
            unique.append(scene)
    return unique


def _scene_matching_entity_ids(scene: dict[str, Any], entity_type: str) -> list[str]:
    if entity_type == "performer":
        ids: list[str] = []
        for appearance in scene.get("performers") or []:
            performer = appearance.get("performer") if isinstance(appearance, dict) else None
            pid = performer.get("id") if isinstance(performer, dict) else None
            if pid:
                ids.append(pid)
        return ids
    if entity_type == "studio":
        studio = scene.get("studio")
        sid = studio.get("id") if isinstance(studio, dict) else None
        return [sid] if sid else []
    if entity_type == "tag":
        return [
            tag["id"]
            for tag in (scene.get("tags") or [])
            if isinstance(tag, dict) and tag.get("id")
        ]
    return []


def _is_scene_relevant(
    scene: dict[str, Any],
    tracked_entities: dict[str, set[str]],
    existing_scene_ids: set[str],
) -> bool:
    if scene.get("id") in existing_scene_ids:
        return True
    for etype in ("performer", "studio", "tag"):
        tracked = tracked_entities.get(etype)
        if tracked and any(eid in tracked for eid in _scene_matching_entity_ids(scene, etype)):
            return True
    return False


def _max_updated_timestamp(scenes: list[dict[str, Any]]) -> str | None:
    timestamps = [s["updated"] for s in scenes if s.get("updated")]
    if not timestamps:
        return None
    return max(timestamps, key=parse_iso_timestamp)


def _min_updated_timestamp(scenes: list[dict[str, Any]]) -> str | None:
    timestamps = [s["updated"] for s in scenes if s.get("updated")]
    if not timestamps:
        return None
    return min(timestamps, key=parse_iso_timestamp)


def _build_tag_catalog_index(
    tags_by_id: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], dict[str, str]]:
    """Build case-insensitive lookup maps (by canonical name, then by alias)."""
    by_name: dict[str, str] = {}
    by_alias: dict[str, str] = {}
    for tid, entry in tags_by_id.items():
        name = entry.get("name")
        if isinstance(name, str) and name:
            by_name[name.casefold()] = tid
        for alias in entry.get("aliases") or []:
            if isinstance(alias, str) and alias:
                by_alias.setdefault(alias.casefold(), tid)
    return by_name, by_alias


def _compute_tag_catalog_watermark(
    now: float,
    tags: list[dict[str, Any]],
    prev_watermark: datetime | None = None,
) -> str:
    """Return max(now - 24h, prev_watermark, max(tag.updated)) as an ISO timestamp."""
    floor_dt = datetime.fromtimestamp(now, tz=UTC) - timedelta(hours=24)
    candidates = [floor_dt]
    if prev_watermark is not None:
        candidates.append(prev_watermark)
    max_updated = _max_updated_timestamp(tags)
    if max_updated:
        candidates.append(parse_iso_timestamp(max_updated))
    return max(candidates).isoformat()


class StashDbClient(StashboxClient):
    _SCENE_FRAGMENT = """
        id
        title
        details
        release_date
        updated
        urls {
            url
            site {
                name
                url
            }
        }
        studio {
            id
            name
            parent {
                id
                name
            }
        }
        images {
            id
            url
        }
        performers {
            performer {
                id
                name
                disambiguation
                gender
                aliases
                birth_date
                breast_type
                cup_size
                ethnicity
                country
                hair_color
                eye_color
                images {
                    id
                    url
                }
            }
        }
        duration
        code
        fingerprints {
            hash
            algorithm
            duration
        }
        tags {
            id
            name
        }
    """

    _QUERY_SCENES = f"""
        query QueryScenes($input: SceneQueryInput!) {{
            queryScenes(input: $input) {{
                scenes {{ {_SCENE_FRAGMENT} }}
                count
            }}
        }}
    """

    _QUERY_TAGS = """
        query QueryTags($input: TagQueryInput!) {
            queryTags(input: $input) {
                count
                tags {
                    id
                    name
                    aliases
                    updated
                }
            }
        }
    """

    def __init__(
        self,
        endpoint: str,
        api_key: str,
        cache: StashboxCache | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        session: requests.Session | None = None,
        wall_clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint
        self.api_key = api_key
        self._cache = cache
        self._rate_limiter = (
            rate_limiter
            if rate_limiter is not None
            else SlidingWindowRateLimiter(
                on_wait=lambda wait: logger.info(
                    f"StashDB rate limit reached ({STASHDB_MAX_REQUESTS_PER_MINUTE} req/"
                    f"{int(STASHDB_RATE_LIMIT_WINDOW_SECONDS)}s); waiting {wait:.1f}s before next request..."
                )
            )
        )
        self._session = session if session is not None else requests.Session()
        self._wall_clock = wall_clock
        self._sleeper = sleeper
        self._tag_catalog_by_name: dict[str, str] | None = None
        self._tag_catalog_by_alias: dict[str, str] | None = None
        self._tag_catalog_loaded_at: float | None = None
        self._headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.api_key:
            self._headers["Apikey"] = self.api_key

    def query_performer_image(self, performer_stash_id: str) -> str | None:
        result = self._gql_query(FIND_PERFORMER_QUERY, {"id": performer_stash_id})
        if result:
            performer_data = (result.get("data") or {}).get("findPerformer")
            if performer_data and performer_data.get("images"):
                return performer_data["images"][0]["url"]
            logger.error(
                f"No image found for performer with Stash ID {performer_stash_id}."
            )
            return None

        logger.error(f"Failed to query performer with Stash ID {performer_stash_id}.")
        return None

    def query_studio_image(self, studio_stash_id: str) -> str | None:
        now = self._wall_clock()
        if self._cache is not None:
            hit, cached_url = self._cache.get_metadata(
                self.endpoint,
                "studio_image",
                studio_stash_id,
                CACHE_METADATA_TTL_SECONDS,
                now,
            )
            if hit:
                logger.debug(f"StashDB cache hit (studio_image) for {studio_stash_id}.")
                return cached_url
            logger.debug(f"StashDB cache miss (studio_image) for {studio_stash_id}; querying StashDB...")

        result = self._gql_query(FIND_STUDIO_QUERY, {"id": studio_stash_id})
        if result:
            studio_data = (result.get("data") or {}).get("findStudio")
            if studio_data and studio_data.get("images"):
                image_url = studio_data["images"][0]["url"]
                if self._cache is not None and image_url:
                    self._cache.set_metadata(
                        self.endpoint, "studio_image", studio_stash_id, image_url, now
                    )
                return image_url
            logger.debug(
                f"No image found for studio with Stash ID {studio_stash_id}."
            )
            return None

        logger.error(f"Failed to query studio with Stash ID {studio_stash_id}.")
        return None

    def query_scenes(self, performer_stash_id: str) -> list[dict[str, Any]]:
        return self.query_scenes_by_performers([performer_stash_id]).get(
            performer_stash_id, []
        )

    def query_scenes_by_performers(
        self, performer_stash_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return self._sync_and_get_scenes("performer", performer_stash_ids)

    def query_scenes_by_studio(self, studio_stash_ids: list[str]) -> list[dict[str, Any]]:
        scenes_by_studio = self._sync_and_get_scenes("studio", studio_stash_ids)
        all_scenes = [
            scene for sid in studio_stash_ids for scene in scenes_by_studio.get(sid, [])
        ]
        return _deduplicate_scenes(all_scenes)

    def query_scenes_by_tag(
        self, tag_id: str, tag_name: str | None = None
    ) -> list[dict[str, Any]]:
        return self.query_scenes_by_tags([(tag_id, tag_name)])

    def query_scenes_by_tags(
        self, tags: list[tuple[str, str | None]]
    ) -> list[dict[str, Any]]:
        tag_ids = [tag_id for tag_id, _ in tags]
        scenes_by_tag = self._sync_and_get_scenes("tag", tag_ids)
        all_scenes = [
            scene for tid in tag_ids for scene in scenes_by_tag.get(tid, [])
        ]
        return _deduplicate_scenes(all_scenes)

    def find_studio_children(self, studio_stash_id: str) -> list[dict]:
        now = self._wall_clock()
        if self._cache is not None:
            hit, cached_children = self._cache.get_metadata(
                self.endpoint,
                "studio_children",
                studio_stash_id,
                CACHE_METADATA_TTL_SECONDS,
                now,
            )
            if hit:
                logger.debug(
                    f"StashDB cache hit (studio_children) for {studio_stash_id}: "
                    f"{len(cached_children)} child studio(s)."
                )
                return cached_children
            logger.debug(f"StashDB cache miss (studio_children) for {studio_stash_id}; querying StashDB...")

        query = """
            query FindStudio($id: ID!) {
                findStudio(id: $id) {
                    child_studios {
                        id
                        name
                    }
                }
            }
        """
        result = self._gql_query(query, {"id": studio_stash_id})
        if result:
            studio_data = (result.get("data") or {}).get("findStudio")
            if studio_data is not None:
                children = studio_data.get("child_studios", [])
                if self._cache is not None:
                    self._cache.set_metadata(
                        self.endpoint, "studio_children", studio_stash_id, children, now
                    )
                return children
        logger.error(f"Failed to find studio children for Stash ID {studio_stash_id}.")
        return []

    def _apply_tag_catalog(
        self, tags_by_id: dict[str, dict[str, Any]], loaded_at: float
    ) -> None:
        self._tag_catalog_by_name, self._tag_catalog_by_alias = _build_tag_catalog_index(
            tags_by_id
        )
        self._tag_catalog_loaded_at = loaded_at

    def _paginate_tags_input(
        self,
        base_input: dict[str, Any],
        stop_before: datetime | None = None,
        context: str = "",
    ) -> list[dict[str, Any]] | None:
        tags: list[dict[str, Any]] = []
        page = 1
        total_tags: int | None = None
        label = context or "tag query"
        last_info_log = self._wall_clock()
        while True:
            page_input = {
                **base_input,
                "per_page": STASHDB_TAGS_PER_PAGE,
                "page": page,
            }
            result = self._gql_query(self._QUERY_TAGS, {"input": page_input})
            if not result:
                return None
            tags_data = (result.get("data") or {}).get("queryTags")
            if not tags_data:
                return None

            page_tags = tags_data.get("tags") or []
            count = tags_data.get("count", 0)
            if total_tags is None:
                total_tags = count
            if not page_tags:
                logger.debug(
                    f"StashDB {label}: page {page} returned 0 tags ({len(tags)}/{total_tags} fetched)."
                )
                break

            tags.extend(page_tags)
            logger.debug(
                f"StashDB {label}: page {page} returned {len(page_tags)} tag(s) "
                f"({len(tags)}/{total_tags} fetched)."
            )
            current_time = self._wall_clock()
            if current_time - last_info_log >= PROGRESS_LOG_INTERVAL_SECONDS:
                logger.info(
                    f"StashDB {label}: page {page} — {len(tags)}/{total_tags} tag(s) fetched so far..."
                )
                last_info_log = current_time

            if len(tags) >= total_tags:
                break

            if stop_before is not None and any(
                tag.get("updated") and parse_iso_timestamp(tag["updated"]) < stop_before
                for tag in page_tags
            ):
                logger.debug(
                    f"StashDB {label}: reached watermark {stop_before.isoformat()} on page {page}; "
                    "stopping pagination."
                )
                break

            page += 1

        return tags

    def _ensure_tag_catalog(self) -> bool:
        now = self._wall_clock()
        if (
            self._tag_catalog_by_name is not None
            and self._tag_catalog_by_alias is not None
            and self._tag_catalog_loaded_at is not None
            and (now - self._tag_catalog_loaded_at) < CACHE_TAG_CATALOG_COOLDOWN_SECONDS
        ):
            return True

        cached: dict[str, Any] | None = None
        if self._cache is not None:
            hit, raw_cached = self._cache.get_metadata(
                self.endpoint, "tag_catalog", "all", ttl_seconds=None
            )
            if (
                hit
                and isinstance(raw_cached, dict)
                and isinstance(raw_cached.get("tags"), dict)
                and isinstance(raw_cached.get("checked_at"), (int, float))
                and isinstance(raw_cached.get("full_synced_at"), (int, float))
            ):
                cached = raw_cached

        if (
            cached is not None
            and (now - cached["full_synced_at"]) < CACHE_FULL_RESYNC_SECONDS
            and (now - cached["checked_at"]) < CACHE_TAG_CATALOG_COOLDOWN_SECONDS
        ):
            self._apply_tag_catalog(cached["tags"], cached["checked_at"])
            logger.debug(
                f"StashDB cache hit (tag_catalog): {len(cached['tags'])} tag(s) loaded."
            )
            return True

        if (
            cached is None
            or (now - cached["full_synced_at"]) >= CACHE_FULL_RESYNC_SECONDS
            or not cached.get("watermark")
        ):
            logger.info("Downloading full StashDB tag catalog for local matching...")
            fetched = self._paginate_tags_input(
                {"sort": "NAME", "direction": "ASC"},
                context="full sync tag catalog",
            )
            if fetched is None:
                if cached is not None:
                    logger.warning(
                        "StashDB full tag catalog sync failed; using existing cached catalog."
                    )
                    self._apply_tag_catalog(cached["tags"], now)
                    return True
                logger.error("Failed to download StashDB tag catalog.")
                return False

            tags_by_id: dict[str, dict[str, Any]] = {}
            for tag in fetched:
                tid = tag.get("id")
                name = tag.get("name")
                if tid and name:
                    tags_by_id[tid] = {
                        "id": tid,
                        "name": name,
                        "aliases": [
                            a
                            for a in (tag.get("aliases") or [])
                            if isinstance(a, str) and a
                        ],
                    }

            watermark = _compute_tag_catalog_watermark(now, fetched)
            if self._cache is not None:
                payload = {
                    "tags": tags_by_id,
                    "watermark": watermark,
                    "checked_at": now,
                    "full_synced_at": now,
                }
                self._cache.set_metadata(
                    self.endpoint, "tag_catalog", "all", payload, now
                )
            self._apply_tag_catalog(tags_by_id, now)
            logger.info(
                f"StashDB tag catalog full sync complete: cached {len(tags_by_id)} tag(s)."
            )
            return True

        stop_before = parse_iso_timestamp(cached["watermark"])
        logger.debug(
            f"StashDB tag catalog delta sync: querying tags updated since {stop_before.isoformat()}..."
        )
        delta_tags = self._paginate_tags_input(
            {"sort": "UPDATED_AT", "direction": "DESC"},
            stop_before=stop_before,
            context="delta sync tag catalog",
        )
        if delta_tags is None:
            logger.warning(
                "StashDB tag catalog delta sync failed; using existing cached catalog."
            )
            self._apply_tag_catalog(cached["tags"], now)
            return True

        tags_by_id = dict(cached["tags"])
        delta_ids: set[str] = set()
        claimed_by: dict[str, str] = {}
        for tag in delta_tags:
            tid = tag.get("id")
            name = tag.get("name")
            if not tid or not name:
                continue
            aliases = [
                a for a in (tag.get("aliases") or []) if isinstance(a, str) and a
            ]
            delta_ids.add(tid)
            tags_by_id[tid] = {
                "id": tid,
                "name": name,
                "aliases": aliases,
            }
            claimed_by[name.casefold()] = tid
            for alias in aliases:
                claimed_by[alias.casefold()] = tid

        evicted_count = 0
        for tid in list(tags_by_id.keys()):
            if tid in delta_ids:
                continue
            entry = tags_by_id[tid]
            entry_name = entry.get("name")
            if isinstance(entry_name, str) and entry_name.casefold() in claimed_by:
                del tags_by_id[tid]
                evicted_count += 1
                continue
            existing_aliases = entry.get("aliases") or []
            filtered_aliases = [
                a
                for a in existing_aliases
                if isinstance(a, str) and a.casefold() not in claimed_by
            ]
            if len(filtered_aliases) != len(existing_aliases):
                tags_by_id[tid] = {**entry, "aliases": filtered_aliases}

        new_watermark = _compute_tag_catalog_watermark(
            now, delta_tags, prev_watermark=stop_before
        )
        if self._cache is not None:
            payload = {
                "tags": tags_by_id,
                "watermark": new_watermark,
                "checked_at": now,
                "full_synced_at": cached["full_synced_at"],
            }
            self._cache.set_metadata(
                self.endpoint, "tag_catalog", "all", payload, now
            )
        self._apply_tag_catalog(tags_by_id, now)
        logger.info(
            f"StashDB tag catalog delta sync: fetched {len(delta_tags)} tag(s), "
            f"evicted {evicted_count} superseded tag(s) ({len(tags_by_id)} total cached)."
        )
        return True

    def find_tag_id(self, tag_name: str) -> str | None:
        if not self._ensure_tag_catalog():
            return None
        key = tag_name.casefold()
        if self._tag_catalog_by_name is not None:
            tag_id = self._tag_catalog_by_name.get(key)
            if tag_id:
                logger.debug(
                    f"Matched tag '{tag_name}' by name in local StashDB tag catalog: {tag_id}."
                )
                return tag_id
        if self._tag_catalog_by_alias is not None:
            tag_id = self._tag_catalog_by_alias.get(key)
            if tag_id:
                logger.debug(
                    f"Matched tag '{tag_name}' by alias in local StashDB tag catalog: {tag_id}."
                )
                return tag_id
        logger.debug(f"Tag '{tag_name}' not found in local StashDB tag catalog.")
        return None

    def _invalidate_entity_metadata(self, entity_type: str, chunk: list[str]) -> None:
        if self._cache is None:
            return
        if entity_type == "studio":
            for sid in chunk:
                self._cache.invalidate_metadata_by_value(
                    self.endpoint, "studio_children", sid
                )

    def _sync_and_get_scenes(
        self, entity_type: str, entity_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        unique_ids = list(dict.fromkeys(entity_ids))
        if not unique_ids:
            return {}

        filter_key = _ENTITY_FILTER_KEY[entity_type]

        if self._cache is None:
            result: dict[str, list[dict[str, Any]]] = {eid: [] for eid in unique_ids}
            seen_per_entity: dict[str, set[str]] = {eid: set() for eid in unique_ids}
            wanted = set(unique_ids)
            chunks = _chunks(unique_ids, STASHDB_MULTI_ID_CHUNK_SIZE)
            logger.info(
                f"StashDB {entity_type} query: {len(unique_ids)} ID(s) across "
                f"{len(chunks)} chunk(s) (cache disabled)."
            )
            last_chunk_info = self._wall_clock()
            for chunk_idx, chunk in enumerate(chunks, start=1):
                context = f"{entity_type} chunk {chunk_idx}/{len(chunks)}"
                logger.debug(f"StashDB {context}: querying {len(chunk)} ID(s)...")
                chunk_scenes = self._paginate_scenes_input(
                    {filter_key: {"value": chunk, "modifier": "INCLUDES"}},
                    context=context,
                )
                if not chunk_scenes:
                    continue
                for scene in chunk_scenes:
                    scene_id = scene.get("id")
                    for eid in _scene_matching_entity_ids(scene, entity_type):
                        if eid in wanted and scene_id and scene_id not in seen_per_entity[eid]:
                            seen_per_entity[eid].add(scene_id)
                            result[eid].append(scene)
                logger.debug(f"StashDB {context}: collected {len(chunk_scenes)} scene(s).")
                if len(chunks) > 1:
                    now = self._wall_clock()
                    if (
                        now - last_chunk_info >= PROGRESS_LOG_INTERVAL_SECONDS
                        or chunk_idx == len(chunks)
                    ):
                        logger.info(
                            f"StashDB {entity_type} query: completed chunk "
                            f"{chunk_idx}/{len(chunks)} ({len(chunk_scenes)} scene(s) in chunk)."
                        )
                        last_chunk_info = now
            return result

        now = self._wall_clock()
        sync_states = self._cache.get_entity_sync_states(
            self.endpoint, entity_type, unique_ids
        )

        full_sync_ids: list[str] = []
        delta_ids: list[str] = []
        for eid in unique_ids:
            state = sync_states.get(eid)
            if state is None or (now - state.full_synced_at) >= CACHE_FULL_RESYNC_SECONDS:
                full_sync_ids.append(eid)
            elif (now - state.checked_at) >= CACHE_COOLDOWN_SECONDS:
                delta_ids.append(eid)

        fresh_count = len(unique_ids) - len(full_sync_ids) - len(delta_ids)
        logger.info(
            f"StashDB {entity_type} sync: {len(unique_ids)} total "
            f"({fresh_count} fresh/cached, {len(full_sync_ids)} full sync, {len(delta_ids)} delta sync)."
        )

        # Step A: Full sync for new or expired entities
        full_chunks = _chunks(full_sync_ids, STASHDB_MULTI_ID_CHUNK_SIZE)
        last_chunk_info = self._wall_clock()
        for chunk_idx, chunk in enumerate(full_chunks, start=1):
            context = f"full sync {entity_type} chunk {chunk_idx}/{len(full_chunks)}"
            logger.debug(f"StashDB {context}: querying {len(chunk)} ID(s)...")
            chunk_scenes = self._paginate_scenes_input(
                {filter_key: {"value": chunk, "modifier": "INCLUDES"}},
                context=context,
            )
            if chunk_scenes is None:
                logger.error(f"Full sync failed for {entity_type} chunk {chunk}.")
                self._invalidate_entity_metadata(entity_type, chunk)
                continue
            watermark = _max_updated_timestamp(chunk_scenes) or (
                datetime.fromtimestamp(now, tz=UTC) - timedelta(minutes=5)
            ).isoformat()
            logger.debug(f"StashDB {context}: saving {len(chunk_scenes)} scene(s) to cache...")
            self._cache.replace_entities_scenes(
                self.endpoint, entity_type, chunk, chunk_scenes, watermark, now
            )
            logger.debug(f"StashDB {context}: cached {len(chunk_scenes)} scene(s).")
            if len(full_chunks) > 1:
                current_time = self._wall_clock()
                if (
                    current_time - last_chunk_info >= PROGRESS_LOG_INTERVAL_SECONDS
                    or chunk_idx == len(full_chunks)
                ):
                    logger.info(
                        f"StashDB full sync ({entity_type}): completed chunk "
                        f"{chunk_idx}/{len(full_chunks)} ({len(chunk_scenes)} scene(s) in chunk)."
                    )
                    last_chunk_info = current_time

        # Step B: Gated global optimistic check for delta-due entities
        uncovered_delta_ids = list(delta_ids)
        if uncovered_delta_ids:
            oldest_checked_at = min(
                sync_states[eid].checked_at for eid in uncovered_delta_ids
            )
            age_seconds = now - oldest_checked_at
            if age_seconds <= CACHE_GLOBAL_OPTIMISTIC_WINDOW_SECONDS:
                logger.debug(
                    f"StashDB global optimistic check ({entity_type}): oldest sync is "
                    f"{age_seconds / 60:.1f}m old; querying latest {STASHDB_SCENES_PER_PAGE} updated scenes..."
                )
                page_result = self._fetch_scenes_page(
                    {
                        "sort": "UPDATED_AT",
                        "direction": "DESC",
                        "per_page": STASHDB_SCENES_PER_PAGE,
                        "page": 1,
                    }
                )
                if page_result is not None:
                    global_scenes, total_count = page_result
                    tracked = self._cache.get_all_tracked_entities(self.endpoint)
                    existing_scene_ids = self._cache.get_existing_scene_ids(
                        self.endpoint,
                        [s["id"] for s in global_scenes if s.get("id")],
                    )
                    relevant_scenes = [
                        s
                        for s in global_scenes
                        if _is_scene_relevant(s, tracked, existing_scene_ids)
                    ]
                    fully_covered = (len(global_scenes) == 0) or (
                        len(global_scenes) >= total_count
                    )
                    newest_on_page = _max_updated_timestamp(global_scenes)
                    oldest_on_page = _min_updated_timestamp(global_scenes)
                    logger.debug(
                        f"StashDB global optimistic check ({entity_type}): fetched "
                        f"{len(global_scenes)}/{total_count} global scene(s), "
                        f"oldest={oldest_on_page}, newest={newest_on_page}."
                    )
                    covered = self._cache.apply_global_update(
                        self.endpoint,
                        relevant_scenes,
                        oldest_on_page,
                        newest_on_page,
                        fully_covered,
                        CACHE_FULL_RESYNC_SECONDS,
                        now,
                    )
                    uncovered_delta_ids = [
                        eid
                        for eid in uncovered_delta_ids
                        if (entity_type, eid) not in covered
                    ]
                    if not uncovered_delta_ids:
                        logger.info(
                            f"StashDB global optimistic check hit: {len(relevant_scenes)} relevant scene(s) updated; "
                            f"covered all {len(delta_ids)} {entity_type}(s)."
                        )
                    else:
                        logger.info(
                            f"StashDB global optimistic check covered "
                            f"{len(delta_ids) - len(uncovered_delta_ids)}/{len(delta_ids)} {entity_type}(s); "
                            f"falling back to filtered delta sync for {len(uncovered_delta_ids)}."
                        )
            else:
                logger.debug(
                    f"StashDB skipping global optimistic check ({entity_type}): oldest sync is "
                    f"{age_seconds / 3600:.1f}h old (> {CACHE_GLOBAL_OPTIMISTIC_WINDOW_SECONDS / 3600:.0f}h window)."
                )

        # Step C: Batched filtered incremental fallback for any uncovered entities
        delta_chunks = _chunks(uncovered_delta_ids, STASHDB_MULTI_ID_CHUNK_SIZE)
        last_chunk_info = self._wall_clock()
        for chunk_idx, chunk in enumerate(delta_chunks, start=1):
            watermarks = [
                parse_iso_timestamp(sync_states[eid].synced_up_to)
                for eid in chunk
                if sync_states[eid].synced_up_to
            ]
            chunk_watermark = min(watermarks) if watermarks else None
            context = f"delta sync {entity_type} chunk {chunk_idx}/{len(delta_chunks)}"
            logger.debug(
                f"StashDB {context}: querying {len(chunk)} ID(s) since "
                f"{chunk_watermark.isoformat() if chunk_watermark else 'beginning'}..."
            )
            chunk_scenes = self._paginate_scenes_input(
                {filter_key: {"value": chunk, "modifier": "INCLUDES"}},
                stop_before=chunk_watermark,
                context=context,
            )
            if chunk_scenes is None:
                logger.error(f"Delta sync failed for {entity_type} chunk {chunk}.")
                self._invalidate_entity_metadata(entity_type, chunk)
                continue
            new_watermark = _max_updated_timestamp(chunk_scenes)
            self._cache.apply_delta_scenes(
                self.endpoint, entity_type, chunk, chunk_scenes, new_watermark, now
            )
            logger.debug(f"StashDB {context}: upserted {len(chunk_scenes)} scene(s).")
            if len(delta_chunks) > 1:
                current_time = self._wall_clock()
                if (
                    current_time - last_chunk_info >= PROGRESS_LOG_INTERVAL_SECONDS
                    or chunk_idx == len(delta_chunks)
                ):
                    logger.info(
                        f"StashDB delta sync ({entity_type}): completed chunk "
                        f"{chunk_idx}/{len(delta_chunks)} ({len(chunk_scenes)} scene(s) in chunk)."
                    )
                    last_chunk_info = current_time

        load_start = self._wall_clock()
        last_load_log = load_start
        logger.info(
            f"Loading cached scenes for {len(unique_ids)} {entity_type}(s) from local SQLite cache..."
        )

        def _on_cache_load_progress(loaded: int, total: int) -> None:
            nonlocal last_load_log
            current = self._wall_clock()
            if current - last_load_log >= PROGRESS_LOG_INTERVAL_SECONDS:
                logger.info(
                    f"Loading cached {entity_type} scenes from SQLite: {loaded}/{total} unique scene(s) loaded..."
                )
                last_load_log = current

        scenes_by_entity = self._cache.get_scenes_for_entities(
            self.endpoint,
            entity_type,
            unique_ids,
            on_progress=_on_cache_load_progress,
        )
        elapsed = self._wall_clock() - load_start
        logger.debug(
            f"StashDB {entity_type} cache load finished in {elapsed:.2f}s for {len(unique_ids)} {entity_type}(s)."
        )
        return scenes_by_entity

    def _fetch_scenes_page(
        self, query_input: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], int] | None:
        result = self._gql_query(self._QUERY_SCENES, {"input": query_input})
        if not result:
            return None
        scenes_data = (result.get("data") or {}).get("queryScenes")
        if not scenes_data:
            return None
        return scenes_data.get("scenes") or [], scenes_data.get("count", 0)

    def _paginate_scenes_input(
        self,
        base_input: dict[str, Any],
        stop_before: datetime | None = None,
        context: str = "",
    ) -> list[dict[str, Any]] | None:
        scenes: list[dict[str, Any]] = []
        page = 1
        total_scenes: int | None = None
        label = context or "query"
        last_info_log = self._wall_clock()
        while True:
            page_input = {
                **base_input,
                "per_page": STASHDB_SCENES_PER_PAGE,
                "page": page,
                "sort": "UPDATED_AT",
                "direction": "DESC",
            }
            page_result = self._fetch_scenes_page(page_input)
            if page_result is None:
                return None

            page_scenes, count = page_result
            if total_scenes is None:
                total_scenes = count
            if not page_scenes:
                logger.debug(
                    f"StashDB {label}: page {page} returned 0 scenes ({len(scenes)}/{total_scenes} fetched)."
                )
                break

            scenes.extend(page_scenes)
            logger.debug(
                f"StashDB {label}: page {page} returned {len(page_scenes)} scene(s) "
                f"({len(scenes)}/{total_scenes} fetched)."
            )
            current_time = self._wall_clock()
            if current_time - last_info_log >= PROGRESS_LOG_INTERVAL_SECONDS:
                logger.info(
                    f"StashDB {label}: page {page} — {len(scenes)}/{total_scenes} scene(s) fetched so far..."
                )
                last_info_log = current_time

            if len(scenes) >= total_scenes:
                break

            if stop_before is not None and any(
                scene.get("updated") and parse_iso_timestamp(scene["updated"]) < stop_before
                for scene in page_scenes
            ):
                logger.debug(
                    f"StashDB {label}: reached watermark {stop_before.isoformat()} on page {page}; "
                    "stopping pagination."
                )
                break

            page += 1

        return scenes

    @staticmethod
    def _get_retry_delay(response: requests.Response, attempt: int) -> float:
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                try:
                    return min(max(float(retry_after), 0.0), 120.0)
                except ValueError:
                    pass
        return float(min(2**attempt, 60))

    def _gql_query(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        for attempt in range(MAX_RETRIES + 1):
            self._rate_limiter.acquire()
            try:
                response = self._session.post(
                    self.endpoint,
                    json={"query": query, "variables": variables},
                    headers=self._headers,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                if attempt < MAX_RETRIES:
                    delay = float(min(2**attempt, 60))
                    logger.warning(
                        f"StashDB request error ({exc}); retrying in {delay:.1f}s "
                        f"(attempt {attempt + 1}/{MAX_RETRIES})."
                    )
                    self._sleeper(delay)
                    continue
                logger.error(f"StashDB request failed after retries: {exc}")
                return None

            if response.status_code == 200:
                try:
                    body = response.json()
                except ValueError as exc:
                    logger.error(f"Failed to decode JSON response from StashDB: {exc}")
                    return None
                if body.get("errors"):
                    logger.error(
                        f"GraphQL errors from {self.endpoint}: {body['errors']}"
                    )
                    if body.get("data") is None:
                        return None
                return body

            if response.status_code == 429 or response.status_code in {500, 502, 503, 504}:
                if attempt < MAX_RETRIES:
                    delay = self._get_retry_delay(response, attempt)
                    logger.warning(
                        f"StashDB query returned status {response.status_code}; retrying in "
                        f"{delay:.1f}s (attempt {attempt + 1}/{MAX_RETRIES})."
                    )
                    self._sleeper(delay)
                    continue

            logger.error(
                f"Query failed with status code {response.status_code}: {response.text}"
            )
            return None

        return None
