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
    MAX_RETRIES,
    REQUEST_TIMEOUT_SECONDS,
    STASHDB_MULTI_ID_CHUNK_SIZE,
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
            rate_limiter if rate_limiter is not None else SlidingWindowRateLimiter()
        )
        self._session = session if session is not None else requests.Session()
        self._wall_clock = wall_clock
        self._sleeper = sleeper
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
                return cached_url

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
            logger.error(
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
                return cached_children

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

    def find_tag_id(self, tag_name: str) -> str | None:
        now = self._wall_clock()
        cache_key = tag_name.lower()
        if self._cache is not None:
            hit, cached_tag_id = self._cache.get_metadata(
                self.endpoint,
                "tag_id",
                cache_key,
                CACHE_METADATA_TTL_SECONDS,
                now,
            )
            if hit:
                return cached_tag_id

        query = """
            query QueryTags($name: String!, $per_page: Int!) {
                queryTags(input: { name: $name, per_page: $per_page }) {
                    tags {
                        id
                        name
                    }
                }
            }
        """
        result = self._gql_query(
            query, {"name": tag_name, "per_page": STASHDB_TAGS_PER_PAGE}
        )
        if result:
            tags = ((result.get("data") or {}).get("queryTags") or {}).get("tags", [])
            for tag in tags:
                if tag["name"].lower() == cache_key:
                    tag_id = tag["id"]
                    if self._cache is not None:
                        self._cache.set_metadata(
                            self.endpoint, "tag_id", cache_key, tag_id, now
                        )
                    return tag_id
        logger.warning(f"Tag '{tag_name}' not found on StashDB.")
        return None

    def _invalidate_entity_metadata(self, entity_type: str, chunk: list[str]) -> None:
        if self._cache is None:
            return
        if entity_type == "tag":
            for tid in chunk:
                self._cache.invalidate_metadata_by_value(self.endpoint, "tag_id", tid)
        elif entity_type == "studio":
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
            for chunk in _chunks(unique_ids, STASHDB_MULTI_ID_CHUNK_SIZE):
                chunk_scenes = self._paginate_scenes_input(
                    {filter_key: {"value": chunk, "modifier": "INCLUDES"}}
                )
                if not chunk_scenes:
                    continue
                for scene in chunk_scenes:
                    scene_id = scene.get("id")
                    for eid in _scene_matching_entity_ids(scene, entity_type):
                        if eid in wanted and scene_id and scene_id not in seen_per_entity[eid]:
                            seen_per_entity[eid].add(scene_id)
                            result[eid].append(scene)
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

        # Step A: Full sync for new or expired entities
        for chunk in _chunks(full_sync_ids, STASHDB_MULTI_ID_CHUNK_SIZE):
            chunk_scenes = self._paginate_scenes_input(
                {filter_key: {"value": chunk, "modifier": "INCLUDES"}}
            )
            if chunk_scenes is None:
                logger.error(f"Full sync failed for {entity_type} chunk {chunk}.")
                self._invalidate_entity_metadata(entity_type, chunk)
                continue
            watermark = _max_updated_timestamp(chunk_scenes) or (
                datetime.fromtimestamp(now, tz=UTC) - timedelta(minutes=5)
            ).isoformat()
            self._cache.replace_entities_scenes(
                self.endpoint, entity_type, chunk, chunk_scenes, watermark, now
            )

        # Step B: Gated global optimistic check for delta-due entities
        uncovered_delta_ids = list(delta_ids)
        if uncovered_delta_ids:
            oldest_checked_at = min(
                sync_states[eid].checked_at for eid in uncovered_delta_ids
            )
            if (now - oldest_checked_at) <= CACHE_GLOBAL_OPTIMISTIC_WINDOW_SECONDS:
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

        # Step C: Batched filtered incremental fallback for any uncovered entities
        for chunk in _chunks(uncovered_delta_ids, STASHDB_MULTI_ID_CHUNK_SIZE):
            watermarks = [
                parse_iso_timestamp(sync_states[eid].synced_up_to)
                for eid in chunk
                if sync_states[eid].synced_up_to
            ]
            chunk_watermark = min(watermarks) if watermarks else None
            chunk_scenes = self._paginate_scenes_input(
                {filter_key: {"value": chunk, "modifier": "INCLUDES"}},
                stop_before=chunk_watermark,
            )
            if chunk_scenes is None:
                logger.error(f"Delta sync failed for {entity_type} chunk {chunk}.")
                self._invalidate_entity_metadata(entity_type, chunk)
                continue
            new_watermark = _max_updated_timestamp(chunk_scenes)
            self._cache.apply_delta_scenes(
                self.endpoint, entity_type, chunk, chunk_scenes, new_watermark, now
            )

        return self._cache.get_scenes_for_entities(
            self.endpoint, entity_type, unique_ids
        )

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
    ) -> list[dict[str, Any]] | None:
        scenes: list[dict[str, Any]] = []
        page = 1
        total_scenes: int | None = None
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
                break

            scenes.extend(page_scenes)
            if len(scenes) >= total_scenes:
                break

            if stop_before is not None and any(
                scene.get("updated") and parse_iso_timestamp(scene["updated"]) < stop_before
                for scene in page_scenes
            ):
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
