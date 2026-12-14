from __future__ import annotations

import copy
import datetime
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from constants import LOCAL_SCENES_PER_PAGE, PERFORMERS_PER_PAGE, PROGRESS_LOG_INTERVAL_SECONDS
from SceneProvenance import (
    SOURCE_KEY,
    apply_provenance_to_details,
    compute_scene_provenance_update,
    format_provenance_value,
)
from StashboxCache import parse_iso_timestamp

if TYPE_CHECKING:
    from LocalStashClient import LocalStashClient
    from MissingStashClient import MissingStashClient
    from StashboxCache import StashboxCache
    from StashboxClient import StashboxClient


class StashCompleter:
    def __init__(
        self,
        config,
        logger,
        stashbox_client: StashboxClient,
        local_stash_client: LocalStashClient,
        missing_stash_client: MissingStashClient,
        clock: Callable[[], float] = time.monotonic,
        cache: StashboxCache | None = None,
    ):
        self.stashbox_client = stashbox_client
        self.local_stash_client = local_stash_client
        self.missing_stash_client = missing_stash_client
        self.config = config
        self.logger = logger
        self._clock = clock
        self._cache = cache
        self._cts_tag_id_cache: dict[str, int] = {}

    def _is_provenance_enabled(self) -> bool:
        value = self.config.get("enableSceneProvenance")
        return True if value is None else bool(value)

    def _get_cts_tag_id(self, tag_name: str) -> int:
        tag_id = self._cts_tag_id_cache.get(tag_name)
        if tag_id is None:
            tag_id = self.missing_stash_client.get_or_create_tag(tag_name)["id"]
            self._cts_tag_id_cache[tag_name] = tag_id
        return tag_id

    def _matching_configured_tags(self, item: dict) -> list[str]:
        configured_by_lower = {
            tag.lower(): tag for tag in (self.config.get("performerTags") or []) if tag
        }
        matched: dict[str, str] = {}
        for tag in item.get("tags") or []:
            tag_name = tag.get("name") or ""
            key = tag_name.lower()
            if key in configured_by_lower:
                matched[key] = tag_name
        return sorted(matched.values(), key=str.casefold)

    def _sync_existing_scene_provenance(
        self,
        source_type: str,
        provenance_by_scene_id: dict[str, str],
        existing_missing_scenes: list[dict] | None = None,
    ) -> int:
        if not self._is_provenance_enabled():
            return 0

        if existing_missing_scenes is None:
            existing_missing_scenes = (
                self.missing_stash_client.find_all_scenes_with_provenance()
            )

        cts_key = SOURCE_KEY[source_type]
        total = len(existing_missing_scenes)
        if total == 0:
            return 0

        self.logger.info(
            f"Syncing {cts_key} provenance across {total} existing missing scene(s)..."
        )
        updated_count = 0
        last_log = self._clock()
        for idx, existing_scene in enumerate(existing_missing_scenes, start=1):
            stash_id = self._get_stash_id(existing_scene)
            if stash_id:
                desired_value = provenance_by_scene_id.get(stash_id)
                update_input = compute_scene_provenance_update(
                    existing_scene, source_type, desired_value, self._get_cts_tag_id
                )
                if update_input is not None:
                    self.missing_stash_client.update_scene(update_input)
                    updated_count += 1
                    self.logger.debug(
                        f"Updated {cts_key} provenance on scene "
                        f"'{existing_scene.get('title')}' (ID: {existing_scene['id']})."
                    )
            last_log = self._maybe_log_progress(
                last_log,
                f"Syncing {cts_key} provenance: {idx}/{total} checked ({updated_count} updated)...",
            )

        self.logger.info(
            f"Provenance sync ({cts_key}) complete: updated {updated_count} scene(s)."
        )
        return updated_count

    def _maybe_log_progress(self, last_log: float, message: str) -> float:
        now = self._clock()
        if now - last_log >= PROGRESS_LOG_INTERVAL_SECONDS:
            self.logger.info(message)
            return now
        return last_log

    def _get_stash_id(self, item: dict) -> str | None:
        """Extract stash_id from an item's stash_ids for the configured endpoint."""
        endpoint = self.config.get("stashboxEndpoint")
        return next(
            (sid["stash_id"] for sid in item.get("stash_ids", []) if sid.get("endpoint") == endpoint),
            None,
        )

    def compare_scenes(self, local_scenes, existing_missing_scenes, stashbox_scenes):
        local_scene_ids = {self._get_stash_id(scene) for scene in local_scenes}
        local_scene_ids.discard(None)
        self.logger.trace(f"Local scene IDs: {local_scene_ids}")
        existing_missing_scene_ids = {self._get_stash_id(scene) for scene in existing_missing_scenes}
        existing_missing_scene_ids.discard(None)
        self.logger.trace(f"Existing missing scene IDs: {existing_missing_scene_ids}")

        new_missing_scenes = [
            scene
            for scene in stashbox_scenes
            if scene["id"] not in local_scene_ids
            and scene["id"] not in existing_missing_scene_ids
        ]
        return new_missing_scenes

    def create_scene(
        self,
        scene,
        performer_ids,
        studio_id,
        provenance_source: str | None = None,
        provenance_value: str | None = None,
    ):
        code = scene["code"]
        title = scene["title"]
        studio_url = scene["urls"][0]["url"] if scene["urls"] else None
        date = scene["release_date"]
        cover_image = scene["images"][0]["url"] if scene["images"] else None
        stash_id = scene["id"]
        tags = scene["tags"]
        tag_ids = []

        for tag in tags:
            missing_tag = self.missing_stash_client.get_or_create_tag(tag["name"])
            tag_ids.append(missing_tag["id"])

        details = scene["details"]
        custom_fields: dict[str, Any] | None = None
        if self._is_provenance_enabled() and provenance_source and provenance_value:
            cts_key = SOURCE_KEY[provenance_source]
            cts_tag_id = self._get_cts_tag_id(cts_key)
            if cts_tag_id not in tag_ids:
                tag_ids.append(cts_tag_id)
            custom_fields = {cts_key: provenance_value}
            details = apply_provenance_to_details(
                details, {provenance_source: provenance_value}
            )

        new_scene = {
            "title": title,
            "code": code,
            "details": details,
            "url": studio_url,
            "studio_id": studio_id,
            "performer_ids": performer_ids,
            "tag_ids": tag_ids,
            "cover_image": cover_image,
            "stash_ids": [
                {
                    "endpoint": self.config.get("stashboxEndpoint"),
                    "stash_id": stash_id,
                }
            ],
        }
        if custom_fields is not None:
            new_scene["custom_fields"] = custom_fields

        try:
            formatted_date = (
                datetime.date.fromisoformat(date).isoformat() if date else None
            )
            new_scene["date"] = formatted_date
        except ValueError:
            pass

        result = self.missing_stash_client.create_scene(new_scene)
        if result:
            return result["id"]

        self.logger.error(f"Failed to create scene '{title}'")
        return None

    def get_or_create_studio_by_stash_id(
        self, studio, parent_studio_id: int | None = None
    ):
        stash_id = studio["id"]
        studio_name = studio["name"]

        studios = self.missing_stash_client.find_studios(
            {
                "name": {
                    "value": studio_name,
                    "modifier": "EQUALS",
                },
                "stash_id_endpoint": {
                    "stash_id": stash_id,
                    "endpoint": self.config.get("stashboxEndpoint"),
                    "modifier": "EQUALS",
                },
            }
        )
        if studios:
            if len(studios) > 1:
                self.logger.warning(
                    f"Multiple studios found with stash ID {stash_id}. Using the first one."
                )

            studio_id = studios[0]["id"]
            self.logger.debug(
                f"Studio found with stash ID {stash_id} with ID: {studio_id}"
            )
            return studio_id

        studio_create_input = {
            "name": studio_name,
            "stash_ids": [
                {"stash_id": stash_id, "endpoint": self.config.get("stashboxEndpoint")}
            ],
        }

        if parent_studio_id:
            studio_create_input["parent_id"] = parent_studio_id

        studio_image = self.stashbox_client.query_studio_image(stash_id)
        if studio_image:
            studio_create_input["image"] = studio_image

        self.logger.debug(f"Creating studio: {studio_name}")
        created_studio = self.missing_stash_client.create_studio(studio_create_input)
        if created_studio:
            studio_id = created_studio["id"]
            self.logger.info(f"Studio created: {studio_name}")
            return studio_id

        self.logger.error(f"Failed to create studio '{studio_name}'")
        return None

    def get_or_create_missing_performer(
        self, local_performer: Any, performer_stash_id: str
    ) -> int | None:
        performer_input = self._convert_local_performer_to_missing_stash_input(local_performer)

        existing_performers = self.missing_stash_client.find_performers_by_stash_id(
            performer_stash_id
        )
        if existing_performers:
            if len(existing_performers) > 1:
                self.logger.warning(
                    f"Multiple performers found with stash ID {performer_stash_id}. Using the first one."
                )

            performer_id = existing_performers[0]["id"]
            self.logger.debug(
                f"Performer {performer_input['name']}: Matched with Stash ID {performer_stash_id} "
                f"to missing Stash ID {performer_id}"
            )

            performer_input["id"] = performer_id
            if performer_input.get("custom_fields"):
                performer_input["custom_fields"] = { "full": performer_input["custom_fields"] }
            self.missing_stash_client.update_performer(performer_input)
            return performer_id

        performer = self.missing_stash_client.create_performer(performer_input)
        if performer:
            self.logger.info(f"Performer created: {performer_input['name']} (stashbox ID: {performer_stash_id})")
            return performer["id"]
        self.logger.error(f"Failed to create performer '{performer_input['name']}'")
        return None

    def _convert_local_performer_to_missing_stash_input(self, local_performer):
        # Use deepcopy to avoid mutating nested structures in the original performer object
        performer_input = copy.deepcopy(local_performer)
        del performer_input["id"]

        tag_ids = [self.missing_stash_client.get_or_create_tag(tag["name"])["id"] for tag in performer_input["tags"]]
        performer_input["tag_ids"] = tag_ids

        keys_to_delete = [
            "tags", "scenes", "scene_count",
            "image_count", "gallery_count", "performer_count",
            "created_at", "updated_at", "image_path",
            "o_counter",
            "groups", "group_count",
            "movies", "movie_count"
        ]
        for key_to_delete in keys_to_delete:
            if key_to_delete in performer_input:
                del performer_input[key_to_delete]

        return performer_input

    def find_selected_local_performers(self):
        selected_performer_tags = self.config.get("performerTags")
        selected_performer_tag_ids = []
        for tag in selected_performer_tags:
            tag_id = self.local_stash_client.find_tag(tag)
            if tag_id:
                selected_performer_tag_ids.append(tag_id["id"])

        performers = []
        page = 1
        self.logger.debug("Searching for local favorite performers...")
        while True:
            performer_filter = {
                "tags": {"value": selected_performer_tag_ids, "modifier": "INCLUDES"}
            }
            filter = {"page": page, "per_page": PERFORMERS_PER_PAGE}
            result = self.local_stash_client.find_performers(performer_filter, filter)
            performers.extend(result)
            self.logger.debug(
                f"Local Stash find_performers: page {page} returned {len(result)} performer(s) "
                f"({len(performers)} total)."
            )
            if len(result) < PERFORMERS_PER_PAGE:
                break
            page += 1

        return performers

    def process_performers(self):
        selected_local_performers = self.find_selected_local_performers()
        selected_local_performers_with_stash_ids = []
        missing_performers_by_stash_id = {}

        total_local = len(selected_local_performers)
        self.logger.info(
            f"Found {total_local} local performer(s); syncing performers to missing Stash..."
        )
        last_log = self._clock()
        for idx, local_performer in enumerate(selected_local_performers, start=1):
            local_performer_name = local_performer["name"]
            performer_stash_id = self._get_stash_id(local_performer)
            if not performer_stash_id:
                endpoint = self.config.get("stashboxEndpoint")
                self.logger.warning(
                    f"Performer {local_performer_name} does not have a Stashbox ID for endpoint {endpoint}. Skipping..."
                )
                continue

            selected_local_performers_with_stash_ids.append(local_performer)
            missing_performer_id = self.get_or_create_missing_performer(
                local_performer, performer_stash_id
            )

            missing_performers_by_stash_id[performer_stash_id] = missing_performer_id
            last_log = self._maybe_log_progress(
                last_log,
                f"Syncing performers to missing Stash: {idx}/{total_local} processed...",
            )

        performer_stash_ids = [
            performer_stash_id
            for local_performer in selected_local_performers_with_stash_ids
            if (performer_stash_id := self._get_stash_id(local_performer))
        ]
        self.logger.info(f"Querying scenes for {len(performer_stash_ids)} performer(s)...")
        scenes_by_performer = self.stashbox_client.query_scenes_by_performers(
            performer_stash_ids
        )

        provenance_entries_by_scene: dict[str, list[tuple[str, list[str]]]] = {}
        if self._is_provenance_enabled():
            for local_performer in selected_local_performers_with_stash_ids:
                performer_stash_id = self._get_stash_id(local_performer)
                if not performer_stash_id:
                    continue
                triggers = self._matching_configured_tags(local_performer)
                filtered_scenes = self._filter_scenes_by_tags(
                    scenes_by_performer.get(performer_stash_id) or []
                )
                for scene in filtered_scenes:
                    provenance_entries_by_scene.setdefault(scene["id"], []).append(
                        (local_performer["name"], triggers)
                    )
        provenance_by_scene_id = {
            sid: format_provenance_value(entries)
            for sid, entries in provenance_entries_by_scene.items()
        }

        total_with_id = len(selected_local_performers_with_stash_ids)
        last_log = self._clock()
        for idx, local_performer in enumerate(selected_local_performers_with_stash_ids, start=1):
            performer_stash_id = self._get_stash_id(local_performer)
            self.logger.debug(
                f"Processing performer {idx}/{total_with_id}: {local_performer['name']}"
            )
            self.process_performer(
                local_performer["id"],
                missing_performers_by_stash_id,
                stashbox_scenes=scenes_by_performer.get(performer_stash_id)
                if performer_stash_id
                else None,
                provenance_by_scene_id=provenance_by_scene_id,
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Processed {idx}/{total_with_id} performer(s)...",
            )

        self._sync_existing_scene_provenance("performer", provenance_by_scene_id)
        self._cleanup_duplicate_missing_scenes()

    def process_performer(
        self,
        local_performer_id: int,
        missing_performers_by_stash_id: dict[str, int],
        stashbox_scenes: list | None = None,
        provenance_by_scene_id: dict[str, str] | None = None,
    ):
        local_performer_details = self.local_stash_client.find_performer(
            local_performer_id
        )
        if not local_performer_details:
            self.logger.error("Failed to retrieve details for performer.")
            return

        self.logger.info(f"Performer {local_performer_details['name']}: Processing...")

        performer_stash_id = self._get_stash_id(local_performer_details)

        missing_performer_id = missing_performers_by_stash_id.get(performer_stash_id)
        missing_performer_details = self.missing_stash_client.find_performer(
            missing_performer_id
        )

        local_scenes = local_performer_details["scenes"]
        existing_missing_scenes = missing_performer_details["scenes"]

        if stashbox_scenes is None:
            stashbox_scenes = self.stashbox_client.query_scenes(performer_stash_id)
        filtered_stashbox_scenes = self._filter_scenes_by_tags(stashbox_scenes)

        destroyed_scenes_stash_ids = self._destroy_obsolete_scenes(
            local_scenes, existing_missing_scenes, filtered_stashbox_scenes
        )

        missing_scenes = self.compare_scenes(
            local_scenes, existing_missing_scenes, filtered_stashbox_scenes
        )

        created_scenes_stash_ids = self._create_missing_scenes(
            missing_scenes,
            missing_performers_by_stash_id,
            provenance_source="performer",
            provenance_by_scene_id=provenance_by_scene_id,
        )

        self._log_performer_summary(
            local_performer_details["name"], created_scenes_stash_ids, destroyed_scenes_stash_ids
        )

    def _filter_scenes_by_tags(self, stashbox_scenes: list) -> list:
        exclude_tags = self.config.get("sceneExcludeTags")
        if not exclude_tags:
            return stashbox_scenes

        filtered = []
        for scene in stashbox_scenes:
            if not scene["tags"]:
                filtered.append(scene)
            else:
                self.logger.trace(f"Scene ID: {scene['id']}")
                self.logger.trace(f"Scene title: {scene['title']}")
                self.logger.trace(f"Scene tags: {scene['tags']}")
                self.logger.trace(f"Exclude tags: {exclude_tags}")
                if not any(tag["name"] in exclude_tags for tag in scene["tags"]):
                    filtered.append(scene)
        self.logger.debug(
            f"Filtered {len(stashbox_scenes)} scene(s) to {len(filtered)} "
            f"(excluded {len(stashbox_scenes) - len(filtered)} by tags {exclude_tags})."
        )
        return filtered

    def _destroy_obsolete_scenes(
        self, local_scenes, existing_missing_scenes, filtered_stashbox_scenes
    ) -> list[str]:
        stashbox_scene_ids = {scene["id"] for scene in filtered_stashbox_scenes}
        local_scene_stash_ids = {self._get_stash_id(scene) for scene in local_scenes}
        local_scene_stash_ids.discard(None)

        destroyed_ids = []
        for existing_missing_scene in existing_missing_scenes:
            stash_id = self._get_stash_id(existing_missing_scene)
            title = existing_missing_scene["title"]
            scene_id = existing_missing_scene["id"]

            if stash_id in local_scene_stash_ids:
                self.missing_stash_client.destroy_scene(scene_id)
                destroyed_ids.append(stash_id)
                self.logger.info(f"Scene {title} (ID: {scene_id}) destroyed.")
            elif stash_id not in stashbox_scene_ids:
                self.missing_stash_client.destroy_scene(scene_id)
                destroyed_ids.append(stash_id)
                self.logger.info(
                    f"Scene {title} (ID: {scene_id}) destroyed as it was no longer found in StashDB scenes."
                )
        return destroyed_ids

    def _create_missing_scenes(
        self,
        missing_scenes,
        missing_performers_by_stash_id: dict[str, int],
        provenance_source: str | None = None,
        provenance_by_scene_id: dict[str, str] | None = None,
    ) -> list[str]:
        total_scenes = len(missing_scenes)
        if total_scenes == 0:
            return []

        self.logger.info(f"Creating up to {total_scenes} missing scene(s)...")
        created_ids: list[str] = []
        skipped_count = 0
        last_log = self._clock()
        for idx, scene in enumerate(missing_scenes, start=1):
            stash_id = scene["id"]
            self.logger.debug(
                f"Processing missing scene {idx}/{total_scenes}: '{scene['title']}' ({stash_id})"
            )

            # Check if scene already exists by stash_id (handles orphaned scenes not linked to performer)
            existing_scenes = self.missing_stash_client.find_scenes_by_stash_id(stash_id)
            if existing_scenes:
                self.logger.debug(
                    f"Scene {scene['title']} already exists with stash_id {stash_id}. Skipping..."
                )
                skipped_count += 1
                self.logger.progress(idx / total_scenes)
                last_log = self._maybe_log_progress(
                    last_log,
                    f"Creating missing scenes: {idx}/{total_scenes} processed "
                    f"({len(created_ids)} created, {skipped_count} skipped)...",
                )
                continue
            parent_studio_id = None
            if (
                "studio" in scene
                and "parent" in scene["studio"]
                and scene["studio"]["parent"]
            ):
                parent_studio_id = self.get_or_create_studio_by_stash_id(
                    scene["studio"]["parent"]
                )

            scene_studio_id = self.get_or_create_studio_by_stash_id(
                scene["studio"], parent_studio_id
            )

            scene_performer_stash_ids = [
                scene_performer["performer"]["id"]
                for scene_performer in scene["performers"]
            ]
            missing_performer_ids = [
                missing_performers_by_stash_id.get(sid)
                for sid in scene_performer_stash_ids
                if missing_performers_by_stash_id.get(sid) is not None
            ]

            created_scene_id = self.create_scene(
                scene,
                missing_performer_ids,
                scene_studio_id,
                provenance_source=provenance_source,
                provenance_value=(provenance_by_scene_id or {}).get(stash_id),
            )
            if created_scene_id:
                self.logger.info(
                    f"Scene {scene['title']} (ID: {created_scene_id}) created"
                )
                created_ids.append(scene["id"])
            self.logger.progress(idx / total_scenes)
            last_log = self._maybe_log_progress(
                last_log,
                f"Creating missing scenes: {idx}/{total_scenes} processed "
                f"({len(created_ids)} created, {skipped_count} skipped)...",
            )
        return created_ids

    def _log_performer_summary(
        self, performer_name: str, created_ids: list, destroyed_ids: list
    ):
        if created_ids or destroyed_ids:
            num_created = len(created_ids)
            num_destroyed = len(destroyed_ids)
            created_msg = f"{num_created} new missing scenes created. " if num_created > 0 else ""
            destroyed_msg = f"{num_destroyed} previously missing scenes destroyed." if num_destroyed > 0 else ""
            msg = f"{created_msg}{destroyed_msg}" if created_msg and destroyed_msg else created_msg or destroyed_msg
            self.logger.info(f"Performer {performer_name}: {msg}")
        else:
            self.logger.info(f"Performer {performer_name}: No changes detected.")

    def _log_process_summary(self, process_name: str, num_created: int):
        if num_created > 0:
            self.logger.info(f"{process_name}: {num_created} new missing scenes created.")
        else:
            self.logger.info(f"{process_name}: No new scenes to create.")

    def remove_newly_added_scenes(self) -> int:
        """Remove scenes from missing Stash that have been added or matched in local Stash."""
        return self._cleanup_duplicate_missing_scenes()

    def _cleanup_duplicate_missing_scenes(self) -> int:
        """Destroy scenes from missing Stash that now exist in local Stash."""
        endpoint = self.config.get("stashboxEndpoint")
        watermark_key = getattr(self.missing_stash_client, "address", "default")

        if self._cache is not None and endpoint:
            hit, watermark = self._cache.get_metadata(
                endpoint,
                "local_cleanup_watermark",
                watermark_key,
                ttl_seconds=None,
            )
            if hit and isinstance(watermark, str) and watermark:
                return self._cleanup_duplicate_missing_scenes_incremental(
                    endpoint, watermark_key, watermark
                )

        initial_watermark: str | None = None
        if self._cache is not None and endpoint:
            try:
                latest = self.local_stash_client.find_scenes_updated_paginated(
                    endpoint, 1, 1
                )
                if latest:
                    initial_watermark = latest[0].get("updated_at")
            except Exception as exc:
                self.logger.debug(
                    f"Could not peek initial local cleanup watermark ({exc}); skipping watermark save."
                )

        destroyed_count = self._cleanup_duplicate_missing_scenes_full(endpoint)
        if self._cache is not None and endpoint and initial_watermark:
            self._cache.set_metadata(
                endpoint,
                "local_cleanup_watermark",
                watermark_key,
                initial_watermark,
                time.time(),
            )
            self.logger.debug(f"Saved initial local cleanup watermark: {initial_watermark}")
        return destroyed_count

    def _cleanup_duplicate_missing_scenes_incremental(
        self, endpoint: str, watermark_key: str, watermark: str
    ) -> int:
        watermark_dt = parse_iso_timestamp(watermark)
        self.logger.info(
            f"Checking newly-added/updated local scenes since {watermark} to remove from missing Stash..."
        )

        recent_stash_ids: list[str] = []
        seen_stash_ids: set[str] = set()
        newest_updated_at: str | None = None
        scanned_local = 0
        page = 1
        last_log = self._clock()
        reached_watermark = False

        while True:
            batch = self.local_stash_client.find_scenes_updated_paginated(
                endpoint, page, LOCAL_SCENES_PER_PAGE
            )
            if not batch:
                break
            if page == 1:
                newest_updated_at = batch[0].get("updated_at")

            for scene in batch:
                scanned_local += 1
                scene_updated = scene.get("updated_at")
                if scene_updated and parse_iso_timestamp(scene_updated) < watermark_dt:
                    reached_watermark = True
                    break
                stash_id = self._get_stash_id(scene)
                if stash_id and stash_id not in seen_stash_ids:
                    seen_stash_ids.add(stash_id)
                    recent_stash_ids.append(stash_id)

            self.logger.debug(
                f"Incremental cleanup: local Stash page {page} scanned "
                f"({scanned_local} scene(s), {len(recent_stash_ids)} recent stash ID(s))."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Incremental cleanup: scanning recent local scenes — page {page} "
                f"({len(recent_stash_ids)} stash ID(s) collected)...",
            )
            if reached_watermark or len(batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1

        destroyed_count = 0
        if recent_stash_ids:
            destroyed_scene_ids: set[int] = set()
            last_log = self._clock()
            total_ids = len(recent_stash_ids)
            for idx in range(0, total_ids, LOCAL_SCENES_PER_PAGE):
                chunk = recent_stash_ids[idx : idx + LOCAL_SCENES_PER_PAGE]
                matches = self.missing_stash_client.find_scenes_by_stash_ids(chunk)
                for missing_scene in matches:
                    scene_id = missing_scene["id"]
                    if scene_id in destroyed_scene_ids:
                        continue
                    destroyed_scene_ids.add(scene_id)
                    self.missing_stash_client.destroy_scene(scene_id)
                    self.logger.info(
                        f"Destroyed missing scene: {missing_scene['title']} (ID: {scene_id})"
                    )
                    destroyed_count += 1
                checked = min(idx + len(chunk), total_ids)
                self.logger.debug(
                    f"Incremental cleanup: checked {checked}/{total_ids} stash ID(s) against missing Stash "
                    f"({destroyed_count} destroyed)."
                )
                last_log = self._maybe_log_progress(
                    last_log,
                    f"Incremental cleanup: checked {checked}/{total_ids} stash ID(s) ({destroyed_count} destroyed)...",
                )

        if (
            self._cache is not None
            and newest_updated_at
            and parse_iso_timestamp(newest_updated_at) > watermark_dt
        ):
            self._cache.set_metadata(
                endpoint,
                "local_cleanup_watermark",
                watermark_key,
                newest_updated_at,
                time.time(),
            )
            self.logger.debug(f"Advanced local cleanup watermark to {newest_updated_at}.")

        if not recent_stash_ids:
            self.logger.info(
                f"Incremental duplicate cleanup complete: no local scenes updated since {watermark} (0 destroyed)."
            )
        else:
            self.logger.info(
                f"Incremental duplicate cleanup complete: checked {len(recent_stash_ids)} recently updated "
                f"local scene stash ID(s) across {scanned_local} scanned scene(s) ({destroyed_count} destroyed)."
            )
        return destroyed_count

    def _cleanup_duplicate_missing_scenes_full(self, endpoint: str | None) -> int:
        if not endpoint:
            return self._cleanup_duplicate_missing_scenes_legacy()

        self.logger.info("Cleaning up duplicate scenes from missing Stash (full sweep)...")
        matched_to_destroy: list[tuple[int, str]] = []
        seen_scene_ids: set[int] = set()
        missing_scanned = 0
        page = 1
        last_log = self._clock()

        try:
            while True:
                missing_scenes_batch = self.missing_stash_client.find_scenes_paginated(
                    page, LOCAL_SCENES_PER_PAGE
                )
                if not missing_scenes_batch:
                    break
                missing_scanned += len(missing_scenes_batch)
                batch_pairs: list[tuple[dict, str]] = []
                unique_batch_sids: list[str] = []
                seen_batch_sids: set[str] = set()

                for missing_scene in missing_scenes_batch:
                    sid = self._get_stash_id(missing_scene)
                    if sid:
                        batch_pairs.append((missing_scene, sid))
                        if sid not in seen_batch_sids:
                            seen_batch_sids.add(sid)
                            unique_batch_sids.append(sid)

                if unique_batch_sids:
                    local_matches = self.local_stash_client.find_scenes_by_stash_ids(
                        endpoint, unique_batch_sids
                    )
                    matched_local_sids = {
                        sid
                        for local_scene in local_matches
                        if (sid := self._get_stash_id(local_scene))
                    }
                    for missing_scene, sid in batch_pairs:
                        scene_id = missing_scene["id"]
                        if sid in matched_local_sids and scene_id not in seen_scene_ids:
                            seen_scene_ids.add(scene_id)
                            matched_to_destroy.append((scene_id, missing_scene["title"]))

                self.logger.debug(
                    f"Cleanup: missing Stash page {page} returned {len(missing_scenes_batch)} scene(s) "
                    f"({missing_scanned} checked, {len(matched_to_destroy)} matched for removal)."
                )
                last_log = self._maybe_log_progress(
                    last_log,
                    f"Cleanup: checking missing Stash scenes — page {page} "
                    f"({missing_scanned} checked, {len(matched_to_destroy)} matched)...",
                )
                if len(missing_scenes_batch) < LOCAL_SCENES_PER_PAGE:
                    break
                page += 1
        except Exception as exc:
            self.logger.warning(
                f"Batch stash_ids_endpoint cleanup failed ({exc}); falling back to legacy full scan."
            )
            return self._cleanup_duplicate_missing_scenes_legacy()

        destroyed_count = 0
        for scene_id, title in matched_to_destroy:
            self.missing_stash_client.destroy_scene(scene_id)
            self.logger.info(f"Destroyed missing scene: {title} (ID: {scene_id})")
            destroyed_count += 1

        self.logger.info(
            f"Duplicate cleanup complete: checked {missing_scanned} missing scene(s) ({destroyed_count} destroyed)."
        )
        return destroyed_count

    def _cleanup_duplicate_missing_scenes_legacy(self) -> int:
        """Destroy scenes from missing Stash that now exist in local Stash using full pagination."""
        self.logger.info("Cleaning up duplicate scenes from missing Stash...")
        self.logger.debug("Building set of local scene stash IDs...")
        local_scene_stash_ids: set[str] = set()
        page = 1
        last_log = self._clock()
        while True:
            local_scenes_batch = self.local_stash_client.find_scenes_paginated(page, LOCAL_SCENES_PER_PAGE)
            if not local_scenes_batch:
                break
            for scene in local_scenes_batch:
                stash_id = self._get_stash_id(scene)
                if stash_id:
                    local_scene_stash_ids.add(stash_id)
            self.logger.debug(
                f"Cleanup: local Stash page {page} returned {len(local_scenes_batch)} scene(s) "
                f"({len(local_scene_stash_ids)} stash IDs collected)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Cleanup: scanning local Stash scenes — page {page} "
                f"({len(local_scene_stash_ids)} stash IDs collected)...",
            )
            if len(local_scenes_batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1

        self.logger.debug(f"Found {len(local_scene_stash_ids)} local scene stash IDs")

        matched_to_destroy: list[tuple[int, str]] = []
        seen_scene_ids: set[int] = set()
        missing_scanned = 0
        page = 1
        last_log = self._clock()
        while True:
            missing_scenes_batch = self.missing_stash_client.find_scenes_paginated(page, LOCAL_SCENES_PER_PAGE)
            if not missing_scenes_batch:
                break
            missing_scanned += len(missing_scenes_batch)
            for missing_scene in missing_scenes_batch:
                missing_scene_stash_id = self._get_stash_id(missing_scene)
                scene_id = missing_scene["id"]
                if (
                    missing_scene_stash_id
                    and missing_scene_stash_id in local_scene_stash_ids
                    and scene_id not in seen_scene_ids
                ):
                    seen_scene_ids.add(scene_id)
                    matched_to_destroy.append((scene_id, missing_scene["title"]))
            self.logger.debug(
                f"Cleanup: missing Stash page {page} returned {len(missing_scenes_batch)} scene(s) "
                f"({missing_scanned} checked, {len(matched_to_destroy)} matched)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Cleanup: checking missing Stash scenes — page {page} "
                f"({missing_scanned} checked, {len(matched_to_destroy)} matched)...",
            )
            if len(missing_scenes_batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1

        destroyed_count = 0
        for scene_id, title in matched_to_destroy:
            self.missing_stash_client.destroy_scene(scene_id)
            self.logger.info(f"Destroyed missing scene: {title} (ID: {scene_id})")
            destroyed_count += 1

        self.logger.info(
            f"Duplicate cleanup complete: checked {missing_scanned} missing scene(s) "
            f"against {len(local_scene_stash_ids)} local stash ID(s) ({destroyed_count} destroyed)."
        )
        return destroyed_count

    def _ensure_performers_for_scenes(self, scenes: list) -> dict[str, int]:
        """Create/find all performers referenced in scenes, returns {stash_id: missing_id} map."""
        unique_performers: list[tuple[str, dict]] = []
        seen_ids: set[str] = set()
        for scene in scenes:
            for scene_performer in scene.get("performers", []):
                performer = scene_performer["performer"]
                performer_stash_id = performer["id"]
                if performer_stash_id not in seen_ids:
                    seen_ids.add(performer_stash_id)
                    unique_performers.append((performer_stash_id, performer))

        total = len(unique_performers)
        if total == 0:
            return {}

        self.logger.info(f"Ensuring {total} unique performer(s) exist in missing Stash...")
        missing_performers_by_stash_id: dict[str, int] = {}
        last_log = self._clock()
        for idx, (performer_stash_id, performer) in enumerate(unique_performers, start=1):
            self.logger.debug(
                f"Checking performer {idx}/{total}: {performer.get('name', 'Unknown')} ({performer_stash_id})"
            )
            missing_id = self._get_or_create_missing_performer_from_stashbox(
                performer, performer_stash_id
            )
            if missing_id is not None:
                missing_performers_by_stash_id[performer_stash_id] = missing_id
            last_log = self._maybe_log_progress(
                last_log,
                f"Ensuring performers in missing Stash: {idx}/{total} checked...",
            )

        self.logger.info(
            f"Ensured {len(missing_performers_by_stash_id)}/{total} performer(s) in missing Stash."
        )
        return missing_performers_by_stash_id

    def _get_or_create_missing_performer_from_stashbox(
        self, stashbox_performer: dict, performer_stash_id: str
    ) -> int | None:
        """Find or create a performer in missing Stash from stashbox performer data."""
        existing_performers = self.missing_stash_client.find_performers_by_stash_id(
            performer_stash_id
        )
        if existing_performers:
            return existing_performers[0]["id"]

        performer_name = stashbox_performer.get("name", "Unknown")
        image_url = None
        if stashbox_performer.get("images"):
            image_url = stashbox_performer["images"][0].get("url")

        performer_in = {
            "name": performer_name,
            "gender": stashbox_performer.get("gender"),
            "image": image_url,
            "stash_ids": [
                {
                    "stash_id": performer_stash_id,
                    "endpoint": self.config.get("stashboxEndpoint"),
                }
            ],
        }

        if stashbox_performer.get("disambiguation"):
            performer_in["disambiguation"] = stashbox_performer["disambiguation"]

        performer = self.missing_stash_client.create_performer(performer_in)
        if performer:
            self.logger.info(f"Performer created: {performer_name} (stashbox ID: {performer_stash_id})")
            return performer["id"]
        self.logger.error(f"Failed to create performer '{performer_name}'")
        return None

    def _resolve_tags(self) -> list[tuple[str, str]]:
        """Resolve configured tag names to local Stash (tag_id, tag_name) pairs."""
        selected_tags = self.config.get("performerTags") or []
        resolved: list[tuple[str, str]] = []
        for tag_name in selected_tags:
            tag = self.local_stash_client.find_tag(tag_name)
            if tag:
                resolved.append((tag["id"], tag.get("name") or tag_name))
            else:
                self.logger.warning(f"Tag '{tag_name}' not found in local Stash.")
        return resolved

    def _resolve_tag_ids(self) -> list[str]:
        """Resolve configured tag names to local Stash tag IDs."""
        return [tag_id for tag_id, _ in self._resolve_tags()]

    def _deduplicate_scenes(self, scenes: list) -> list:
        """Deduplicate scenes by stashbox ID."""
        seen = set()
        unique = []
        for scene in scenes:
            if scene["id"] not in seen:
                seen.add(scene["id"])
                unique.append(scene)
        return unique

    def find_selected_local_studios(self):
        tag_ids = self._resolve_tag_ids()
        if not tag_ids:
            self.logger.warning("No valid tags found for studio selection.")
            return []
        return self.local_stash_client.find_studios_by_tags(tag_ids)

    def process_studios(self):
        selected_studios = self.find_selected_local_studios()
        if not selected_studios:
            self.logger.info("No studios found with configured tags.")
            self._sync_existing_scene_provenance("studio", {})
            return

        endpoint = self.config.get("stashboxEndpoint")
        all_studio_stash_ids = []
        studio_entries_by_id: dict[str, list[tuple[str, list[str]]]] = {}
        for studio in selected_studios:
            studio_stash_id = self._get_stash_id(studio)
            if not studio_stash_id:
                self.logger.warning(
                    f"Studio {studio['name']} does not have a Stashbox ID for endpoint {endpoint}. Skipping..."
                )
                continue

            triggers = self._matching_configured_tags(studio)
            studio_entries_by_id.setdefault(studio_stash_id, []).append(
                (studio["name"], triggers)
            )
            all_studio_stash_ids.append(studio_stash_id)
            self.logger.info(f"Studio {studio['name']}: Collecting sub-studios...")
            children = self.stashbox_client.find_studio_children(studio_stash_id)
            for child in children:
                all_studio_stash_ids.append(child["id"])
                studio_entries_by_id.setdefault(child["id"], []).append(
                    (f"{child['name']} (via {studio['name']})", triggers)
                )
                self.logger.debug(f"  Sub-studio: {child['name']} ({child['id']})")

        if not all_studio_stash_ids:
            self.logger.info("No studios with valid Stashbox IDs found.")
            self._sync_existing_scene_provenance("studio", {})
            return

        self.logger.info(f"Querying scenes for {len(all_studio_stash_ids)} studio(s)...")
        stashbox_scenes = self.stashbox_client.query_scenes_by_studio(all_studio_stash_ids)
        stashbox_scenes = self._deduplicate_scenes(stashbox_scenes)
        self.logger.info(f"Found {len(stashbox_scenes)} unique scenes from StashDB.")

        filtered_scenes = self._filter_scenes_by_tags(stashbox_scenes)

        provenance_by_scene_id: dict[str, str] = {}
        if self._is_provenance_enabled():
            for scene in filtered_scenes:
                scene_studio_id = (scene.get("studio") or {}).get("id")
                entries = studio_entries_by_id.get(scene_studio_id, [])
                if entries:
                    provenance_by_scene_id[scene["id"]] = format_provenance_value(entries)

        self.logger.info(
            f"Comparing {len(filtered_scenes)} scene(s) against local and missing Stash..."
        )
        local_scenes = self.local_stash_client.find_all_scenes()
        existing_missing_scenes = (
            self.missing_stash_client.find_all_scenes_with_provenance()
            if self._is_provenance_enabled()
            else self.missing_stash_client.find_all_scenes()
        )
        self.logger.debug(
            f"Loaded {len(local_scenes)} local scene(s) and "
            f"{len(existing_missing_scenes)} existing missing scene(s)."
        )
        missing_scenes = self.compare_scenes(local_scenes, existing_missing_scenes, filtered_scenes)
        self.logger.info(f"Found {len(missing_scenes)} new missing scenes to create.")

        missing_performers_by_stash_id = self._ensure_performers_for_scenes(missing_scenes)
        created_ids = self._create_missing_scenes(
            missing_scenes,
            missing_performers_by_stash_id,
            provenance_source="studio",
            provenance_by_scene_id=provenance_by_scene_id,
        )
        self._sync_existing_scene_provenance(
            "studio",
            provenance_by_scene_id,
            existing_missing_scenes=existing_missing_scenes,
        )
        self._cleanup_duplicate_missing_scenes()
        self._log_process_summary("Studios", len(created_ids))

    def process_tags(self):
        resolved_parent_tags = self._resolve_tags()
        if not resolved_parent_tags:
            self.logger.warning("No valid tags found for tag selection.")
            self._sync_existing_scene_provenance("tag", {})
            return

        resolved_tags: list[tuple[str, str]] = []
        seen_tag_ids: set[str] = set()
        tag_entries_by_stash_id: dict[str, list[tuple[str, list[str]]]] = {}
        for parent_tag_id, parent_tag_name in resolved_parent_tags:
            child_tags = self.local_stash_client.find_child_tags(parent_tag_id)
            if not child_tags:
                self.logger.info(f"No child tags found for tag ID {parent_tag_id}.")
                continue

            for child_tag in child_tags:
                tag_name = child_tag["name"]
                stashbox_tag_id = self._get_stash_id(child_tag)
                if stashbox_tag_id:
                    self.logger.debug(
                        f"Tag '{tag_name}': Using local stash_id {stashbox_tag_id}."
                    )
                else:
                    self.logger.info(f"Tag '{tag_name}': Looking up on StashDB...")
                    stashbox_tag_id = self.stashbox_client.find_tag_id(tag_name)
                    if not stashbox_tag_id:
                        self.logger.warning(f"Tag '{tag_name}' not found on StashDB. Skipping...")
                        continue

                tag_entries_by_stash_id.setdefault(stashbox_tag_id, []).append(
                    (tag_name, [parent_tag_name])
                )
                if stashbox_tag_id not in seen_tag_ids:
                    seen_tag_ids.add(stashbox_tag_id)
                    resolved_tags.append((stashbox_tag_id, tag_name))

        if not resolved_tags:
            self.logger.info("No tags with valid Stashbox IDs found.")
            self._sync_existing_scene_provenance("tag", {})
            return

        self.logger.info(f"Querying scenes for {len(resolved_tags)} tag(s)...")
        all_stashbox_scenes = self.stashbox_client.query_scenes_by_tags(resolved_tags)
        all_stashbox_scenes = self._deduplicate_scenes(all_stashbox_scenes)
        self.logger.info(f"Found {len(all_stashbox_scenes)} unique scenes from StashDB.")

        filtered_scenes = self._filter_scenes_by_tags(all_stashbox_scenes)

        provenance_by_scene_id: dict[str, str] = {}
        if self._is_provenance_enabled():
            for scene in filtered_scenes:
                entries: list[tuple[str, list[str]]] = []
                for scene_tag in scene.get("tags") or []:
                    tid = scene_tag.get("id")
                    if tid in tag_entries_by_stash_id:
                        entries.extend(tag_entries_by_stash_id[tid])
                if entries:
                    provenance_by_scene_id[scene["id"]] = format_provenance_value(entries)

        self.logger.info(
            f"Comparing {len(filtered_scenes)} scene(s) against local and missing Stash..."
        )
        local_scenes = self.local_stash_client.find_all_scenes()
        existing_missing_scenes = (
            self.missing_stash_client.find_all_scenes_with_provenance()
            if self._is_provenance_enabled()
            else self.missing_stash_client.find_all_scenes()
        )
        self.logger.debug(
            f"Loaded {len(local_scenes)} local scene(s) and "
            f"{len(existing_missing_scenes)} existing missing scene(s)."
        )
        missing_scenes = self.compare_scenes(local_scenes, existing_missing_scenes, filtered_scenes)
        self.logger.info(f"Found {len(missing_scenes)} new missing scenes to create.")

        missing_performers_by_stash_id = self._ensure_performers_for_scenes(missing_scenes)
        created_ids = self._create_missing_scenes(
            missing_scenes,
            missing_performers_by_stash_id,
            provenance_source="tag",
            provenance_by_scene_id=provenance_by_scene_id,
        )
        self._sync_existing_scene_provenance(
            "tag",
            provenance_by_scene_id,
            existing_missing_scenes=existing_missing_scenes,
        )
        self._cleanup_duplicate_missing_scenes()
        self._log_process_summary("Tags", len(created_ids))

    def process_scene_by_id(self, scene_id: int):
        scene = self.local_stash_client.find_scene_by_id(scene_id)
        if not scene:
            self.logger.error(f"Scene {scene_id} not found.")
            return

        stashbox_id = self._get_stash_id(scene)
        if not stashbox_id:
            self.logger.error(f"Scene {scene_id} does not have a stashbox ID.")
            return

        self.process_scene_by_stashbox_id(stashbox_id)

    def process_scene_by_stashbox_id(self, stashbox_id: str):
        scenes = self.missing_stash_client.find_scenes_by_stash_id(stashbox_id)
        if scenes:
            if len(scenes) > 1:
                self.logger.warning(
                    f"Multiple scenes found with stashbox ID {stashbox_id}. Using the first one."
                )

            scene = scenes[0]
            self.missing_stash_client.destroy_scene(scene["id"])
            self.logger.info(
                f"Scene {scene['title']} (ID: {scene['id']}, Stashbox ID: {stashbox_id}) "
                f"destroyed as it was found in the local Stash."
            )
