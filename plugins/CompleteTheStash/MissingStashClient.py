from typing import Any

from stashapi.stashapp import StashInterface

from graphql_queries import (
    MISSING_STUDIO_SYNC_FRAGMENT,
    MISSING_TAG_SYNC_FRAGMENT,
    PERFORMER_SYNC_FRAGMENT,
    SCENE_FRAGMENT,
    SCENE_LOOKUP_FRAGMENT,
    SCENE_PROVENANCE_FRAGMENT,
)
from stash_types import Performer, Scene, Studio, Tag


def _normalize_stash_ids(stash_ids: list[dict[str, str]] | None) -> list[dict[str, str]]:
    if not stash_ids:
        return []
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in stash_ids:
        if not isinstance(entry, dict):
            continue
        endpoint = entry.get("endpoint")
        stash_id = entry.get("stash_id")
        if endpoint and stash_id:
            pair = (str(endpoint), str(stash_id))
            if pair not in seen:
                seen.add(pair)
                normalized.append({"endpoint": pair[0], "stash_id": pair[1]})
    return normalized


class MissingStashClient:
    def __init__(self, scheme: str, host: str, port: int, api_key: str, stashbox_endpoint: str, logger: Any) -> None:
        self.address = f"{scheme}://{host}:{port}"
        self.stashbox_endpoint = stashbox_endpoint
        self.missing_stash = StashInterface(
            {
                "scheme": scheme,
                "host": host,
                "port": port,
                "apikey": api_key,
                "logger": logger,
            }
        )
        self.logger = logger
        self._tag_cache: dict[str, Tag] = {}
        self._tag_cache_by_stash_id: dict[tuple[str, str], Tag] = {}
        self._newly_created_tags: list[Tag] = []

    def pop_newly_created_tags(self) -> list[Tag]:
        created = list(self._newly_created_tags)
        self._newly_created_tags.clear()
        return created

    def _cache_tag(
        self,
        tag: Tag | None,
        extra_name_key: str | None = None,
        stash_ids: list[dict[str, str]] | None = None,
    ) -> None:
        if not isinstance(tag, dict):
            return
        if extra_name_key:
            self._tag_cache[extra_name_key.casefold()] = tag
        if tag.get("name"):
            self._tag_cache[tag["name"].casefold()] = tag
        for entry in _normalize_stash_ids(stash_ids if stash_ids is not None else tag.get("stash_ids")):
            self._tag_cache_by_stash_id[(entry["endpoint"], entry["stash_id"])] = tag

    def get_configuration(self) -> dict[str, Any]:
        return self.missing_stash.get_configuration()

    def get_or_create_tag(
        self, tag_name: str, stash_ids: list[dict[str, str]] | None = None
    ) -> Tag:
        normalized_stash_ids = _normalize_stash_ids(stash_ids)
        for entry in normalized_stash_ids:
            cached_by_sid = self._tag_cache_by_stash_id.get(
                (entry["endpoint"], entry["stash_id"])
            )
            if cached_by_sid is not None:
                return cached_by_sid

        cache_key = tag_name.casefold()
        cached_tag = self._tag_cache.get(cache_key)
        if cached_tag is not None:
            for entry in normalized_stash_ids:
                self._tag_cache_by_stash_id[(entry["endpoint"], entry["stash_id"])] = cached_tag
            return cached_tag

        tag: Tag | None = None
        for entry in normalized_stash_ids:
            try:
                found = self.missing_stash.find_tags(
                    {
                        "stash_id_endpoint": {
                            "endpoint": entry["endpoint"],
                            "stash_id": entry["stash_id"],
                            "modifier": "EQUALS",
                        }
                    },
                    fragment="id name",
                )
                if found:
                    tag = found[0]
                    break
            except Exception as exc:
                self.logger.debug(
                    f"Tag stash_id_endpoint lookup failed ({exc}); falling back to name lookup."
                )
                break

        if not tag:
            # Use create=False first to avoid stashapi's info-level logging on creation
            tag = self.missing_stash.find_tag({"name": tag_name}, create=False)

        created_new = False
        if not tag:
            self.logger.debug(f"Could not find tag with name='{tag_name}', creating")
            if normalized_stash_ids:
                try:
                    tag = self.missing_stash.create_tag(
                        {"name": tag_name, "stash_ids": normalized_stash_ids}
                    )
                except Exception as exc:
                    self.logger.warning(
                        f"Creating tag '{tag_name}' with stash_ids failed ({exc}); retrying without stash_ids."
                    )
                    tag = self.missing_stash.create_tag({"name": tag_name})
            else:
                tag = self.missing_stash.create_tag({"name": tag_name})
            created_new = bool(tag)

        if tag:
            self._cache_tag(tag, extra_name_key=tag_name, stash_ids=normalized_stash_ids)
            if created_new:
                self._newly_created_tags.append(tag)
        return tag

    def create_scene(self, scene_data: dict[str, Any]) -> Scene | None:
        return self.missing_stash.create_scene(scene_data)

    def update_scene(self, scene_data: dict[str, Any]) -> Scene | None:
        return self.missing_stash.update_scene(scene_data)

    def destroy_scene(self, scene_id: int) -> None:
        scene = self.missing_stash.find_scene(scene_id, fragment="id")
        if scene:
            self.missing_stash.destroy_scene(scene_id)

    def find_studios(
        self, studio_filter: dict[str, Any], fragment: str | None = None
    ) -> list[Studio]:
        if fragment is None:
            return self.missing_stash.find_studios(studio_filter)
        return self.missing_stash.find_studios(studio_filter, fragment=fragment)

    def find_all_studios_for_sync(self) -> list[Studio]:
        return self.missing_stash.find_studios(fragment=MISSING_STUDIO_SYNC_FRAGMENT)

    def create_studio(self, studio_data: dict[str, Any]) -> Studio | None:
        return self.missing_stash.create_studio(studio_data)

    def update_studio(self, studio_data: dict[str, Any]) -> Studio | None:
        return self.missing_stash.update_studio(studio_data)

    def find_all_tags_for_sync(self) -> list[Tag]:
        return self.missing_stash.find_tags(fragment=MISSING_TAG_SYNC_FRAGMENT)

    def find_tags_by_stash_id(
        self,
        endpoint: str,
        stash_id: str,
        fragment: str = MISSING_TAG_SYNC_FRAGMENT,
    ) -> list[Tag]:
        try:
            return self.missing_stash.find_tags(
                {
                    "stash_id_endpoint": {
                        "endpoint": endpoint,
                        "stash_id": stash_id,
                        "modifier": "EQUALS",
                    }
                },
                fragment=fragment,
            )
        except Exception as exc:
            self.logger.debug(f"Missing tag stash_id_endpoint lookup failed ({exc}).")
            return []

    def find_tag_by_name_for_sync(self, tag_name: str) -> Tag | None:
        return self.missing_stash.find_tag(
            {"name": tag_name}, create=False, fragment=MISSING_TAG_SYNC_FRAGMENT
        )

    def create_tag(self, tag_data: dict[str, Any]) -> Tag | None:
        tag_name = tag_data.get("name", "tag")
        try:
            tag = self.missing_stash.create_tag(tag_data)
        except Exception as exc:
            if "stash_ids" not in tag_data:
                raise
            self.logger.warning(
                f"Creating tag '{tag_name}' with stash_ids failed ({exc}); retrying without stash_ids."
            )
            fallback_data = {k: v for k, v in tag_data.items() if k != "stash_ids"}
            tag = self.missing_stash.create_tag(fallback_data)
        self._cache_tag(tag)
        return tag

    def update_tag(self, tag_data: dict[str, Any]) -> Tag | None:
        tag_label = tag_data.get("name") or tag_data.get("id")
        try:
            tag = self.missing_stash.update_tag(tag_data)
        except Exception as exc:
            if "stash_ids" not in tag_data:
                raise
            self.logger.warning(
                f"Updating tag '{tag_label}' with stash_ids failed ({exc}); retrying without stash_ids."
            )
            fallback_data = {k: v for k, v in tag_data.items() if k != "stash_ids"}
            tag = self.missing_stash.update_tag(fallback_data)
        self._cache_tag(tag)
        return tag

    def create_performer(self, performer_data: dict[str, Any]) -> Performer | None:
        return self.missing_stash.create_performer(performer_data)

    def update_performer(self, performer_data: dict[str, Any]) -> Performer | None:
        return self.missing_stash.update_performer(performer_data)

    def find_scenes_by_stash_id(self, stash_id: str) -> list[Scene]:
        return self.missing_stash.find_scenes(
            {
                "stash_id_endpoint": {
                    "stash_id": stash_id,
                    "endpoint": self.stashbox_endpoint,
                    "modifier": "EQUALS",
                }
            },
            fragment=SCENE_LOOKUP_FRAGMENT,
        )

    def find_scenes_by_stash_ids(self, stash_ids: list[str]) -> list[Scene]:
        if not stash_ids:
            return []
        try:
            return self.missing_stash.find_scenes(
                {
                    "stash_ids_endpoint": {
                        "endpoint": self.stashbox_endpoint,
                        "stash_ids": stash_ids,
                        "modifier": "EQUALS",
                    }
                },
                fragment=SCENE_FRAGMENT,
            )
        except Exception as exc:
            self.logger.warning(
                f"Batch stash_ids_endpoint query failed ({exc}); falling back to per-ID queries."
            )
            scenes: list[Scene] = []
            seen_ids: set[int] = set()
            for sid in stash_ids:
                for scene in self.find_scenes_by_stash_id(sid):
                    scene_id = scene.get("id")
                    if scene_id is not None and scene_id not in seen_ids:
                        seen_ids.add(scene_id)
                        scenes.append(scene)
            return scenes

    def find_performers_by_stash_id(self, stash_id: str) -> list[Performer]:
        return self.missing_stash.find_performers(
            {
                "stash_id_endpoint": {
                    "stash_id": stash_id,
                    "endpoint": self.stashbox_endpoint,
                    "modifier": "EQUALS",
                }
            },
            fragment=PERFORMER_SYNC_FRAGMENT,
        )

    def find_performers_by_stash_ids(self, stash_ids: list[str]) -> list[Performer]:
        if not stash_ids:
            return []
        try:
            return self.missing_stash.find_performers(
                {
                    "stash_ids_endpoint": {
                        "endpoint": self.stashbox_endpoint,
                        "stash_ids": stash_ids,
                        "modifier": "EQUALS",
                    }
                },
                fragment=PERFORMER_SYNC_FRAGMENT,
            )
        except Exception as exc:
            self.logger.warning(
                f"Batch performer stash_ids_endpoint query failed ({exc}); falling back to per-ID queries."
            )
            performers: list[Performer] = []
            seen_ids: set[int | str] = set()
            for sid in stash_ids:
                for performer in self.find_performers_by_stash_id(sid):
                    performer_id = performer.get("id")
                    if performer_id is not None and performer_id not in seen_ids:
                        seen_ids.add(performer_id)
                        performers.append(performer)
            return performers

    def find_all_scenes(self) -> list[Scene]:
        return self.missing_stash.find_scenes(fragment=SCENE_FRAGMENT)

    def find_all_scenes_with_provenance(self) -> list[Scene]:
        return self.missing_stash.find_scenes(fragment=SCENE_PROVENANCE_FRAGMENT)

    def find_scenes_paginated(self, page: int, per_page: int) -> list[Scene]:
        """Find scenes with pagination support."""
        filter = {"page": page, "per_page": per_page}
        return self.missing_stash.find_scenes(filter=filter, fragment=SCENE_FRAGMENT)
