from __future__ import annotations

import copy
import datetime
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from constants import (
    LOCAL_SCENES_PER_PAGE,
    LOCAL_STUDIOS_PER_PAGE,
    NEEDS_MATCH_TAG_NAME,
    PERFORMERS_PER_PAGE,
    PROGRESS_LOG_INTERVAL_SECONDS,
    STASHDB_ENDPOINT,
)
from FingerprintMatcher import FingerprintIndex, extract_local_scene_fingerprints
from graphql_queries import (
    LOCAL_STUDIO_SYNC_FRAGMENT,
    LOCAL_TAG_SYNC_FRAGMENT,
    MISSING_STUDIO_SYNC_FRAGMENT,
    MISSING_TAG_SYNC_FRAGMENT,
)
from SceneProvenance import (
    SOURCE_KEY,
    apply_provenance_to_details,
    compute_scene_provenance_update,
    format_provenance_value,
    has_any_provenance,
    has_other_source_provenance,
    has_source_provenance,
)
from StashboxCache import parse_iso_timestamp

if TYPE_CHECKING:
    from LocalStashClient import LocalStashClient
    from MissingStashClient import MissingStashClient
    from StashboxCache import StashboxCache
    from StashboxClient import StashboxClient


_UNSET = object()


def _is_timestamp_up_to_date(local_ts: str, synced_ts: str) -> bool:
    try:
        return parse_iso_timestamp(local_ts) <= parse_iso_timestamp(synced_ts)
    except ValueError:
        return local_ts == synced_ts


def _is_default_stash_image_url(image_url: str) -> bool:
    query = parse_qs(urlparse(image_url).query)
    return any(v.lower() == "true" for v in query.get("default", []))


def _merge_stash_ids(
    local_stash_ids: list[dict[str, str]] | None,
    existing_stash_ids: list[dict[str, str]] | None = None,
    required_endpoint: str | None = None,
    required_stash_id: str | None = None,
) -> list[dict[str, str]]:
    """Merge local and existing stash_ids without duplicating endpoints or pairs."""
    merged: list[dict[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    local_endpoints: set[str] = set()

    for entry in local_stash_ids or []:
        if not isinstance(entry, dict):
            continue
        ep = entry.get("endpoint")
        sid = entry.get("stash_id")
        if ep and sid:
            pair = (str(ep), str(sid))
            local_endpoints.add(pair[0])
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                merged.append({"endpoint": pair[0], "stash_id": pair[1]})

    for entry in existing_stash_ids or []:
        if not isinstance(entry, dict):
            continue
        ep = entry.get("endpoint")
        sid = entry.get("stash_id")
        if ep and sid:
            pair = (str(ep), str(sid))
            if pair[0] in local_endpoints:
                continue
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                merged.append({"endpoint": pair[0], "stash_id": pair[1]})

    if required_endpoint and required_stash_id:
        pair = (str(required_endpoint), str(required_stash_id))
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            merged.append({"endpoint": pair[0], "stash_id": pair[1]})

    return merged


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
        self._missing_tag_id_cache: dict[str, int] = {}
        self._missing_tag_id_by_stash_id: dict[tuple[str, str], int] = {}
        self._missing_studio_id_cache: dict[str, int] = {}

    def _is_provenance_enabled(self) -> bool:
        value = self.config.get("enableSceneProvenance")
        return True if value is None else bool(value)

    def _is_fingerprint_tagging_enabled(self) -> bool:
        return bool(self.config.get("tagUnmatchedByFingerprint", False))

    def _local_fingerprint_cache_key(self, endpoint: str) -> str:
        conn = getattr(self.local_stash_client, "server_connection", None)
        local_url = None
        if isinstance(conn, dict):
            scheme = conn.get("Scheme") or conn.get("scheme")
            host = conn.get("Host") or conn.get("host")
            port = conn.get("Port") or conn.get("port")
            if host:
                local_url = f"{scheme or 'http'}://{host}:{port or ''}"
        return f"{local_url or 'local'}|{endpoint}"

    def _sync_local_fingerprint_cache(self, endpoint: str) -> str:
        """Backfill or incrementally update cached fingerprints for unmatched local scenes."""
        assert self._cache is not None
        fp_cache_key = self._local_fingerprint_cache_key(endpoint)
        hit, watermark = self._cache.get_metadata(
            fp_cache_key,
            "local_fingerprints",
            "watermark",
            ttl_seconds=None,
        )
        if hit and isinstance(watermark, str) and watermark:
            watermark_dt = parse_iso_timestamp(watermark)
            self.logger.info(
                f"Incrementally syncing local scene fingerprints updated since {watermark}..."
            )
            upserts: list[tuple[str, str, str, int | None]] = []
            delete_scene_ids: list[str] = []
            newest_updated_at: str | None = None
            page = 1
            scanned = 0
            last_log = self._clock()
            reached_watermark = False

            while True:
                batch = self.local_stash_client.find_all_scenes_updated_for_fingerprints_paginated(
                    page, LOCAL_SCENES_PER_PAGE
                )
                if not batch:
                    break
                if page == 1:
                    newest_updated_at = batch[0].get("updated_at")
                for scene in batch:
                    if not isinstance(scene, dict):
                        continue
                    scanned += 1
                    scene_updated = scene.get("updated_at")
                    if scene_updated and parse_iso_timestamp(scene_updated) < watermark_dt:
                        reached_watermark = True
                        break
                    sid = str(scene.get("id") or "")
                    if not sid:
                        continue
                    if self._get_stash_id(scene):
                        delete_scene_ids.append(sid)
                    else:
                        fps = extract_local_scene_fingerprints(scene)
                        delete_scene_ids.append(sid)
                        for alg, norm_hash, dur in fps:
                            upserts.append((sid, alg, norm_hash, dur))
                self.logger.debug(
                    f"Local fingerprint delta sync: page {page} scanned {len(batch)} scene(s) "
                    f"({scanned} total)."
                )
                last_log = self._maybe_log_progress(
                    last_log,
                    f"Syncing local scene fingerprints incrementally: {scanned} scene(s) checked...",
                )
                if reached_watermark or len(batch) < LOCAL_SCENES_PER_PAGE:
                    break
                page += 1

            self._cache.upsert_and_delete_local_scene_fingerprints(
                fp_cache_key, upserts, delete_scene_ids
            )
            if newest_updated_at:
                self._cache.set_metadata(
                    fp_cache_key,
                    "local_fingerprints",
                    "watermark",
                    newest_updated_at,
                    time.time(),
                )
            self.logger.info(
                f"Local fingerprint delta sync finished: checked {scanned} scene(s), "
                f"updated {len(upserts)} fingerprint(s)."
            )
            return fp_cache_key

        self.logger.info(
            f"Backfilling local scene fingerprints (scenes without {endpoint} stash_id)..."
        )
        self._cache.clear_local_scene_fingerprints(fp_cache_key)
        initial_watermark: str | None = None
        try:
            latest = self.local_stash_client.find_all_scenes_updated_for_fingerprints_paginated(
                1, 1
            )
            if latest and isinstance(latest[0], dict):
                initial_watermark = latest[0].get("updated_at")
        except Exception as exc:
            self.logger.debug(f"Could not peek initial fingerprint watermark ({exc}).")

        page = 1
        total_count: int | None = None
        scanned = 0
        stored_rows = 0
        max_updated_at: str | None = None
        last_log = self._clock()
        while True:
            result = self.local_stash_client.find_unmatched_scenes_fingerprints_paginated(
                endpoint, page, LOCAL_SCENES_PER_PAGE, get_count=(page == 1)
            )
            if isinstance(result, tuple) and len(result) == 2:
                total_count, batch = result
            else:
                batch = result
            if not batch:
                break
            page_rows: list[tuple[str, str, str, int | None]] = []
            for scene in batch:
                if not isinstance(scene, dict):
                    continue
                scanned += 1
                sid = str(scene.get("id") or "")
                if not sid:
                    continue
                scene_updated = scene.get("updated_at")
                if scene_updated and (
                    max_updated_at is None
                    or parse_iso_timestamp(scene_updated) > parse_iso_timestamp(max_updated_at)
                ):
                    max_updated_at = scene_updated
                for alg, norm_hash, dur in extract_local_scene_fingerprints(scene):
                    page_rows.append((sid, alg, norm_hash, dur))
            if page_rows:
                self._cache.insert_local_scene_fingerprints(fp_cache_key, page_rows)
                stored_rows += len(page_rows)
            total_suffix = f"/{total_count}" if total_count is not None else ""
            self.logger.debug(
                f"Local fingerprint backfill: page {page} fetched {len(batch)} scene(s) "
                f"({scanned}{total_suffix} total, {stored_rows} fingerprint(s))."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Backfilling local scene fingerprints: {scanned}{total_suffix} scene(s) processed...",
            )
            if len(batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1

        watermark_to_save = initial_watermark or max_updated_at
        if watermark_to_save:
            self._cache.set_metadata(
                fp_cache_key,
                "local_fingerprints",
                "watermark",
                watermark_to_save,
                time.time(),
            )
        self.logger.info(
            f"Local fingerprint backfill finished: {scanned} unmatched scene(s), "
            f"{stored_rows} fingerprint(s) cached."
        )
        return fp_cache_key

    def _iter_live_unmatched_local_fingerprints(
        self, endpoint: str
    ) -> list[tuple[str, str, str, int | None]]:
        rows: list[tuple[str, str, str, int | None]] = []
        page = 1
        while True:
            result = self.local_stash_client.find_unmatched_scenes_fingerprints_paginated(
                endpoint, page, LOCAL_SCENES_PER_PAGE, get_count=(page == 1)
            )
            batch = result[1] if isinstance(result, tuple) and len(result) == 2 else result
            if not batch:
                break
            for scene in batch:
                if not isinstance(scene, dict):
                    continue
                sid = str(scene.get("id") or "")
                if not sid:
                    continue
                for alg, norm_hash, dur in extract_local_scene_fingerprints(scene):
                    rows.append((sid, alg, norm_hash, dur))
            if len(batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1
        return rows

    def _collect_unmatched_stashbox_scenes(
        self,
        filtered_scenes: list[dict],
        missing_scenes: list[dict],
        existing_missing_scenes: list[dict],
    ) -> list[dict]:
        target_ids = {s.get("id") for s in missing_scenes if s.get("id")}
        target_ids.update(
            sid for s in existing_missing_scenes if (sid := self._get_stash_id(s))
        )
        return [s for s in filtered_scenes if s.get("id") in target_ids]

    def _iter_local_scenes_with_tag(self, tag_id: str) -> list[dict]:
        """Return all local Stash scenes currently tagged with `tag_id`."""
        scenes: list[dict] = []
        page = 1
        while True:
            batch = self.local_stash_client.find_scenes_by_tag_paginated(
                tag_id, page, LOCAL_SCENES_PER_PAGE
            )
            if not batch:
                break
            for scene in batch:
                if isinstance(scene, dict):
                    scenes.append(scene)
            if len(batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1
        return scenes

    def _tag_unmatched_local_scenes_by_fingerprint(
        self, stashbox_scenes: list[dict]
    ) -> list[str]:
        """Match un-stash-id'd local scenes against missing stashbox scenes by fingerprint and tag them."""
        if not self._is_fingerprint_tagging_enabled():
            return []
        endpoint = self.config.get("stashboxEndpoint")
        if not endpoint or not stashbox_scenes:
            return []

        deduped_scenes = self._deduplicate_scenes(stashbox_scenes)
        missing_fp_field = sum(1 for s in deduped_scenes if "fingerprints" not in s)
        if missing_fp_field > 0 and endpoint == STASHDB_ENDPOINT:
            self.logger.warning(
                f"{missing_fp_field}/{len(deduped_scenes)} missing scene(s) from cache lack "
                "fingerprint data; run 'Clear StashDB Cache' to populate fingerprints for existing cached scenes."
            )

        index = FingerprintIndex.from_stashbox_scenes(deduped_scenes)
        if index.is_empty:
            self.logger.info(
                "No missing scenes have usable fingerprints for local matching."
            )
            return []

        if self._cache is not None:
            fp_cache_key = self._sync_local_fingerprint_cache(endpoint)
            fp_rows = self._cache.iter_local_scene_fingerprints(fp_cache_key)
        else:
            fp_rows = iter(self._iter_live_unmatched_local_fingerprints(endpoint))

        best_match_by_scene: dict[str, tuple[str, str, int]] = {}
        scanned_rows = 0
        for local_sid, alg, norm_hash, dur in fp_rows:
            scanned_rows += 1
            existing_best = best_match_by_scene.get(local_sid)
            if existing_best is not None and existing_best[2] == 0:
                continue
            match = index.find_best_match([(alg, norm_hash, dur)])
            if match is not None and (
                existing_best is None or match[2] < existing_best[2]
            ):
                best_match_by_scene[local_sid] = match

        if not best_match_by_scene:
            self.logger.info(
                f"Fingerprint matching checked {scanned_rows} local fingerprint(s) against "
                f"{index.scene_count} missing scene(s): 0 match(es) found."
            )
            return []

        matched_ids = list(best_match_by_scene.keys())
        tag = self.local_stash_client.get_or_create_tag(NEEDS_MATCH_TAG_NAME, create=False)
        already_tagged_ids: set[str] = set()
        if tag and tag.get("id"):
            already_tagged_ids = {
                str(s["id"])
                for s in self._iter_local_scenes_with_tag(str(tag["id"]))
                if s.get("id")
            }

        to_tag = [sid for sid in matched_ids if sid not in already_tagged_ids]
        if not to_tag:
            self.logger.info(
                f"Fingerprint matching checked {scanned_rows} local fingerprint(s) against "
                f"{index.scene_count} missing scene(s): all {len(matched_ids)} matched scene(s) "
                f"already tagged with '{NEEDS_MATCH_TAG_NAME}'."
            )
            return []

        if not tag or not tag.get("id"):
            tag = self.local_stash_client.get_or_create_tag(NEEDS_MATCH_TAG_NAME, create=True)
            if not tag or not tag.get("id"):
                self.logger.warning(
                    f"Could not find or create tag '{NEEDS_MATCH_TAG_NAME}' on local Stash."
                )
                return []

        for local_sid in to_tag:
            remote_sid, alg, dist = best_match_by_scene[local_sid]
            self.logger.debug(
                f"Fingerprint match ({alg}, distance={dist}): local scene {local_sid} "
                f"matches missing stashbox scene {remote_sid}; tagging with '{NEEDS_MATCH_TAG_NAME}'."
            )
        self.local_stash_client.bulk_update_scene_tags(to_tag, str(tag["id"]), "ADD")
        skipped = len(matched_ids) - len(to_tag)
        skipped_note = f" ({skipped} already tagged)" if skipped > 0 else ""
        self.logger.info(
            f"Fingerprint matching checked {scanned_rows} local fingerprint(s) against "
            f"{index.scene_count} missing scene(s): tagged {len(to_tag)} local scene(s) "
            f"with '{NEEDS_MATCH_TAG_NAME}'{skipped_note}."
        )
        return to_tag

    def _cleanup_matched_needs_match_tags(self) -> int:
        """Remove `cts_needs_match` from local scenes that now have a stashbox ID."""
        if not self._is_fingerprint_tagging_enabled():
            return 0
        endpoint = self.config.get("stashboxEndpoint")
        if not endpoint:
            return 0
        tag = self.local_stash_client.get_or_create_tag(NEEDS_MATCH_TAG_NAME, create=False)
        if not tag or not tag.get("id"):
            return 0

        tag_id = str(tag["id"])
        resolved_ids = [
            str(scene["id"])
            for scene in self._iter_local_scenes_with_tag(tag_id)
            if scene.get("id") and self._get_stash_id(scene)
        ]

        if resolved_ids:
            self.local_stash_client.bulk_update_scene_tags(resolved_ids, tag_id, "REMOVE")
            self.logger.info(
                f"Removed '{NEEDS_MATCH_TAG_NAME}' from {len(resolved_ids)} matched local scene(s)."
            )
        return len(resolved_ids)

    @staticmethod
    def _extract_tag_stash_ids(tag: dict[str, Any]) -> list[dict[str, str]] | None:
        extracted: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entry in tag.get("stash_ids") or []:
            if not isinstance(entry, dict):
                continue
            endpoint = entry.get("endpoint")
            stash_id = entry.get("stash_id")
            if endpoint and stash_id:
                pair = (str(endpoint), str(stash_id))
                if pair not in seen:
                    seen.add(pair)
                    extracted.append({"endpoint": pair[0], "stash_id": pair[1]})
        return extracted or None

    def _get_missing_tag_id(
        self,
        tag_name: str,
        stash_ids: list[dict[str, str]] | None = None,
    ) -> int:
        if stash_ids:
            for entry in stash_ids:
                ep = entry.get("endpoint")
                sid = entry.get("stash_id")
                if ep and sid:
                    cached_sid_id = self._missing_tag_id_by_stash_id.get((str(ep), str(sid)))
                    if cached_sid_id is not None:
                        return cached_sid_id

        cache_key = tag_name.casefold()
        tag_id = self._missing_tag_id_cache.get(cache_key)
        if tag_id is not None:
            if stash_ids:
                for entry in stash_ids:
                    ep = entry.get("endpoint")
                    sid = entry.get("stash_id")
                    if ep and sid:
                        self._missing_tag_id_by_stash_id[(str(ep), str(sid))] = tag_id
            return tag_id

        if stash_ids:
            tag = self.missing_stash_client.get_or_create_tag(
                tag_name, stash_ids=stash_ids
            )
        else:
            tag = self.missing_stash_client.get_or_create_tag(tag_name)
        tag_id = tag["id"]
        self._missing_tag_id_cache[cache_key] = tag_id
        if stash_ids:
            for entry in stash_ids:
                ep = entry.get("endpoint")
                sid = entry.get("stash_id")
                if ep and sid:
                    self._missing_tag_id_by_stash_id[(str(ep), str(sid))] = tag_id
        return tag_id

    def _get_cts_tag_id(self, tag_name: str) -> int:
        return self._get_missing_tag_id(tag_name)

    def _get_selection_tags(self) -> list[str]:
        selected = self.config.get("selectionTags")
        if selected is None:
            selected = self.config.get("performerTags")
        return selected or []

    def _matching_configured_tags(self, item: dict) -> list[str]:
        configured_by_lower = {
            tag.lower(): tag for tag in self._get_selection_tags() if tag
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
        prune_orphans: bool = True,
        cleared_orphan_candidates: set[str] | None = None,
        progress_range: tuple[float, float] | None = None,
    ) -> int:
        if not self._is_provenance_enabled():
            self._report_progress(1.0, progress_range)
            return 0

        if existing_missing_scenes is None:
            scenes = self.missing_stash_client.find_all_scenes_with_provenance()
            existing_missing_scenes = list(scenes) if scenes is not None else []

        cts_key = SOURCE_KEY[source_type]
        total = len(existing_missing_scenes)
        if total == 0:
            self._report_progress(1.0, progress_range)
            return 0

        self.logger.info(
            f"Syncing {cts_key} provenance across {total} existing missing scene(s)..."
        )
        updated_count = 0
        destroyed_count = 0
        destroyed_ids: set[Any] = set()
        progress_step = max(1, total // 50)
        last_log = self._clock()
        for idx, existing_scene in enumerate(existing_missing_scenes, start=1):
            changed = False
            stash_id = self._get_stash_id(existing_scene)
            if stash_id:
                desired_value = provenance_by_scene_id.get(stash_id)
                is_clearing = not (desired_value or "").strip()
                had_this_source = is_clearing and has_source_provenance(
                    existing_scene, source_type
                )
                if (
                    had_this_source
                    and not has_other_source_provenance(existing_scene, source_type)
                    and prune_orphans
                ):
                    self.missing_stash_client.destroy_scene(existing_scene["id"])
                    destroyed_count += 1
                    changed = True
                    if existing_scene.get("id") is not None:
                        destroyed_ids.add(existing_scene["id"])
                    self.logger.info(
                        f"Destroyed scene '{existing_scene.get('title')}' (ID: {existing_scene['id']}) "
                        f"after clearing last provenance ({cts_key})."
                    )
                else:
                    update_input = compute_scene_provenance_update(
                        existing_scene, source_type, desired_value, self._get_cts_tag_id
                    )
                    if update_input is not None:
                        self.missing_stash_client.update_scene(update_input)
                        self._apply_provenance_update_in_memory(
                            existing_scene, update_input, cts_key
                        )
                        updated_count += 1
                        changed = True
                        self.logger.debug(
                            f"Updated {cts_key} provenance on scene "
                            f"'{existing_scene.get('title')}' (ID: {existing_scene['id']})."
                        )
                    if (
                        had_this_source
                        and cleared_orphan_candidates is not None
                        and existing_scene.get("id") is not None
                    ):
                        cleared_orphan_candidates.add(str(existing_scene["id"]))
            if changed or idx % progress_step == 0 or idx == total:
                self._report_progress(idx / total, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Syncing {cts_key} provenance: {idx}/{total} checked "
                f"({updated_count} updated, {destroyed_count} destroyed)...",
            )

        if destroyed_ids:
            existing_missing_scenes[:] = [
                scene
                for scene in existing_missing_scenes
                if scene.get("id") not in destroyed_ids
            ]

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Provenance sync ({cts_key}) complete: updated {updated_count} scene(s), "
            f"destroyed {destroyed_count} orphaned scene(s)."
        )
        return updated_count

    def _prune_orphaned_provenance_scenes(
        self,
        cleared_scene_ids: set[str],
        existing_missing_scenes: list[dict[str, Any]] | None = None,
        progress_range: tuple[float, float] | None = None,
    ) -> int:
        """Destroy scenes whose CTS provenance was cleared in an Update All run and retain none."""
        if not self._is_provenance_enabled() or not cleared_scene_ids:
            self._report_progress(1.0, progress_range)
            return 0

        if existing_missing_scenes is None:
            scenes = self.missing_stash_client.find_all_scenes_with_provenance()
            existing_missing_scenes = list(scenes) if scenes is not None else []
        total = len(existing_missing_scenes)
        self.logger.info(
            f"Checking {len(cleared_scene_ids)} candidate(s) for orphaned scene pruning across {total} missing scene(s)..."
        )
        progress_step = max(1, total // 25) if total else 1
        destroyed_count = 0
        destroyed_ids: set[Any] = set()
        last_log = self._clock()
        for idx, scene in enumerate(existing_missing_scenes, start=1):
            scene_id = scene.get("id")
            destroyed = False
            if (
                scene_id is not None
                and str(scene_id) in cleared_scene_ids
                and not has_any_provenance(scene)
            ):
                self.missing_stash_client.destroy_scene(scene_id)
                destroyed_count += 1
                destroyed_ids.add(scene_id)
                destroyed = True
                self.logger.info(
                    f"Destroyed orphaned scene '{scene.get('title')}' (ID: {scene_id}) "
                    f"after clearing all CTS provenance."
                )
            if total and (destroyed or idx % progress_step == 0 or idx == total):
                self._report_progress(idx / total, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Orphaned scene pruning: {idx}/{total} checked ({destroyed_count} destroyed)...",
            )

        if destroyed_ids:
            existing_missing_scenes[:] = [
                scene
                for scene in existing_missing_scenes
                if scene.get("id") not in destroyed_ids
            ]

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Orphaned scene pruning complete: destroyed {destroyed_count} scene(s)."
        )
        return destroyed_count

    def _maybe_log_progress(self, last_log: float, message: str) -> float:
        now = self._clock()
        if now - last_log >= PROGRESS_LOG_INTERVAL_SECONDS:
            self.logger.info(message)
            return now
        return last_log

    def _report_progress(
        self,
        fraction: float,
        progress_range: tuple[float, float] | None = (0.0, 1.0),
    ) -> None:
        if progress_range is None:
            return
        start, end = progress_range
        clamped = max(0.0, min(1.0, fraction))
        self.logger.progress(start + (end - start) * clamped)

    @staticmethod
    def _subrange(
        progress_range: tuple[float, float] | None,
        sub_start: float,
        sub_end: float,
    ) -> tuple[float, float] | None:
        if progress_range is None:
            return None
        start, end = progress_range
        span = end - start
        return (start + span * sub_start, start + span * sub_end)

    def _load_existing_missing_scenes(self) -> list[dict[str, Any]]:
        self.logger.info("Loading existing scenes from missing Stash...")
        scenes = (
            self.missing_stash_client.find_all_scenes_with_provenance()
            if self._is_provenance_enabled()
            else self.missing_stash_client.find_all_scenes()
        )
        result = list(scenes) if scenes is not None else []
        self.logger.info(
            f"Loaded {len(result)} existing scene(s) from missing Stash."
        )
        return result

    @staticmethod
    def _apply_provenance_update_in_memory(
        existing_scene: dict[str, Any],
        update_input: dict[str, Any],
        cts_key: str,
    ) -> None:
        if "details" in update_input:
            existing_scene["details"] = update_input["details"]
        if isinstance(update_input.get("custom_fields"), dict):
            cf_op = update_input["custom_fields"]
            cf = dict(existing_scene.get("custom_fields") or {})
            for key, value in (cf_op.get("partial") or {}).items():
                cf[key] = value
            for key in cf_op.get("remove") or []:
                cf.pop(key, None)
            existing_scene["custom_fields"] = cf
        if "tag_ids" in update_input:
            existing_by_id = {
                tag["id"]: tag
                for tag in (existing_scene.get("tags") or [])
                if isinstance(tag, dict) and "id" in tag
            }
            existing_scene["tags"] = [
                existing_by_id.get(tid, {"id": tid, "name": cts_key})
                for tid in update_input["tag_ids"]
            ]

    def _get_stash_id(self, item: dict) -> str | None:
        """Extract stash_id from an item's stash_ids for the configured endpoint."""
        endpoint = self.config.get("stashboxEndpoint")
        return next(
            (sid["stash_id"] for sid in item.get("stash_ids", []) if sid.get("endpoint") == endpoint),
            None,
        )

    def create_scene(
        self,
        scene,
        performer_ids,
        studio_id,
        provenance_source: str | None = None,
        provenance_value: str | None = None,
        created_scenes_out: list[dict[str, Any]] | None = None,
    ):
        code = scene["code"]
        title = scene["title"]
        studio_url = scene["urls"][0]["url"] if scene["urls"] else None
        date = scene["release_date"]
        cover_image = scene["images"][0]["url"] if scene["images"] else None
        stash_id = scene["id"]
        tags = scene["tags"]
        tag_ids = []
        tag_records: list[dict[str, Any]] = []

        endpoint = self.config.get("stashboxEndpoint")
        for tag in tags:
            tag_stash_id = tag.get("uuid") or tag.get("id")
            tag_stash_ids = (
                [{"endpoint": endpoint, "stash_id": str(tag_stash_id)}]
                if endpoint and tag_stash_id
                else None
            )
            tid = self._get_missing_tag_id(tag["name"], stash_ids=tag_stash_ids)
            tag_ids.append(tid)
            tag_records.append({"id": tid, "name": tag["name"]})

        details = scene["details"]
        custom_fields: dict[str, Any] | None = None
        if self._is_provenance_enabled() and provenance_source and provenance_value:
            cts_key = SOURCE_KEY[provenance_source]
            cts_tag_id = self._get_cts_tag_id(cts_key)
            if cts_tag_id not in tag_ids:
                tag_ids.append(cts_tag_id)
                tag_records.append({"id": cts_tag_id, "name": cts_key})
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
            if created_scenes_out is not None:
                created_scenes_out.append(
                    {
                        "id": result["id"],
                        "title": title,
                        "details": details or "",
                        "stash_ids": copy.deepcopy(new_scene["stash_ids"]),
                        "tags": tag_records,
                        "custom_fields": dict(custom_fields) if custom_fields else {},
                    }
                )
            return result["id"]

        self.logger.error(f"Failed to create scene '{title}'")
        return None

    def _convert_local_studio_to_missing_stash_input(
        self,
        local_studio: dict[str, Any],
        stash_id: str | None = None,
        parent_studio_id: int | None = None,
    ) -> dict[str, Any]:
        endpoint = self.config.get("stashboxEndpoint")
        studio_input: dict[str, Any] = {}
        allowed_fields = (
            "name",
            "urls",
            "aliases",
            "details",
            "rating100",
            "favorite",
            "ignore_auto_tag",
            "organized",
            "custom_fields",
        )
        for field in allowed_fields:
            if field in local_studio and local_studio[field] is not None:
                studio_input[field] = copy.deepcopy(local_studio[field])

        copied_stash_ids = _merge_stash_ids(
            local_studio.get("stash_ids"),
            required_endpoint=endpoint if (stash_id and endpoint) else None,
            required_stash_id=stash_id if (stash_id and endpoint) else None,
        )
        if copied_stash_ids:
            studio_input["stash_ids"] = copied_stash_ids

        if local_studio.get("tags"):
            studio_input["tag_ids"] = [
                self._get_missing_tag_id(
                    tag["name"], stash_ids=self._extract_tag_stash_ids(tag)
                )
                for tag in local_studio["tags"]
                if isinstance(tag, dict) and tag.get("name")
            ]

        if parent_studio_id:
            studio_input["parent_id"] = parent_studio_id

        if local_studio.get("image"):
            studio_input["image"] = local_studio["image"]
        else:
            image_path = local_studio.get("image_path")
            if (
                isinstance(image_path, str)
                and image_path
                and not _is_default_stash_image_url(image_path)
            ):
                image_data = self.local_stash_client.download_studio_image(local_studio)
                if isinstance(image_data, str) and image_data:
                    studio_input["image"] = image_data
            if not studio_input.get("image") and stash_id:
                studio_image = self.stashbox_client.query_studio_image(stash_id)
                if isinstance(studio_image, str) and studio_image:
                    studio_input["image"] = studio_image

        return studio_input

    def _missing_item_conflicts_with_local(
        self, missing_item: dict[str, Any], local_stash_id: str | None
    ) -> bool:
        missing_sid = self._get_stash_id(missing_item)
        return bool(missing_sid and missing_sid != local_stash_id)

    def _find_missing_studio_match(
        self,
        local_studio: dict[str, Any],
        missing_by_stash_id: dict[str, dict[str, Any]] | None = None,
        missing_by_name: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        endpoint = self.config.get("stashboxEndpoint")
        local_sid = self._get_stash_id(local_studio)
        if local_sid and endpoint:
            if missing_by_stash_id is not None:
                found = missing_by_stash_id.get(local_sid)
                if found is not None:
                    return found
            else:
                studios = self.missing_stash_client.find_studios(
                    {
                        "stash_id_endpoint": {
                            "stash_id": local_sid,
                            "endpoint": endpoint,
                            "modifier": "EQUALS",
                        }
                    },
                    fragment=MISSING_STUDIO_SYNC_FRAGMENT,
                )
                if isinstance(studios, list) and studios and isinstance(studios[0], dict):
                    return studios[0]

        name = local_studio.get("name")
        if not isinstance(name, str) or not name:
            return None
        name_lower = name.casefold()
        candidates: list[dict[str, Any]] = []
        if missing_by_name is not None:
            candidates = missing_by_name.get(name_lower, [])
        else:
            found_by_name = self.missing_stash_client.find_studios(
                {"name": {"value": name, "modifier": "EQUALS"}},
                fragment=MISSING_STUDIO_SYNC_FRAGMENT,
            )
            if isinstance(found_by_name, list):
                candidates = [
                    item
                    for item in found_by_name
                    if isinstance(item, dict)
                    and (item.get("name") or "").casefold() == name_lower
                ]

        for candidate in candidates:
            if not self._missing_item_conflicts_with_local(candidate, local_sid):
                return candidate
        return None

    def _ensure_local_studio_in_missing_stash(
        self,
        local_studio_or_id: dict[str, Any] | int | str,
        visiting: set[str] | None = None,
        local_by_id: dict[str, dict[str, Any]] | None = None,
        missing_by_stash_id: dict[str, dict[str, Any]] | None = None,
        missing_by_name: dict[str, list[dict[str, Any]]] | None = None,
        resolved_local_ids: dict[str, int] | None = None,
    ) -> int | None:
        if visiting is None:
            visiting = set()

        local_studio: dict[str, Any] | None
        if isinstance(local_studio_or_id, dict):
            local_studio = local_studio_or_id
            local_id = local_studio.get("id")
        else:
            local_id = local_studio_or_id
            local_id_str = str(local_id)
            if resolved_local_ids is not None and local_id_str in resolved_local_ids:
                return resolved_local_ids[local_id_str]
            if local_by_id is not None and local_id_str in local_by_id:
                local_studio = local_by_id[local_id_str]
            else:
                fetched = self.local_stash_client.find_studio_by_id(local_id)
                local_studio = fetched if isinstance(fetched, dict) else None

        if not isinstance(local_studio, dict):
            return None

        local_id = local_studio.get("id")
        local_id_str = str(local_id) if local_id is not None else None
        if local_id_str is not None:
            if resolved_local_ids is not None and local_id_str in resolved_local_ids:
                return resolved_local_ids[local_id_str]
            if local_id_str in visiting:
                self.logger.warning(
                    f"Detected studio hierarchy cycle involving '{local_studio.get('name')}'; skipping parent link."
                )
                return None

        local_sid = self._get_stash_id(local_studio)
        if local_sid and local_sid in self._missing_studio_id_cache:
            cached = self._missing_studio_id_cache[local_sid]
            if resolved_local_ids is not None and local_id_str is not None:
                resolved_local_ids[local_id_str] = cached
            return cached

        existing_missing = self._find_missing_studio_match(
            local_studio,
            missing_by_stash_id=missing_by_stash_id,
            missing_by_name=missing_by_name,
        )
        if existing_missing is not None:
            missing_id = existing_missing["id"]
            if local_sid:
                self._missing_studio_id_cache[local_sid] = missing_id
            if resolved_local_ids is not None and local_id_str is not None:
                resolved_local_ids[local_id_str] = missing_id
            return missing_id

        next_visiting = set(visiting)
        if local_id_str is not None:
            next_visiting.add(local_id_str)

        parent_missing_id: int | None = None
        local_parent = local_studio.get("parent_studio")
        if isinstance(local_parent, dict) and local_parent.get("id") is not None:
            parent_missing_id = self._ensure_local_studio_in_missing_stash(
                local_parent["id"],
                visiting=next_visiting,
                local_by_id=local_by_id,
                missing_by_stash_id=missing_by_stash_id,
                missing_by_name=missing_by_name,
                resolved_local_ids=resolved_local_ids,
            )

        studio_input = self._convert_local_studio_to_missing_stash_input(
            local_studio, stash_id=local_sid, parent_studio_id=parent_missing_id
        )
        created_studio = self.missing_stash_client.create_studio(studio_input)
        if isinstance(created_studio, dict) and created_studio.get("id") is not None:
            missing_id = created_studio["id"]
            if local_sid:
                self._missing_studio_id_cache[local_sid] = missing_id
            if resolved_local_ids is not None and local_id_str is not None:
                resolved_local_ids[local_id_str] = missing_id
            if isinstance(local_studio.get("name"), str) and local_studio["name"]:
                created_record = {
                    "id": missing_id,
                    "name": studio_input.get("name") or local_studio["name"],
                    "stash_ids": studio_input.get("stash_ids") or [],
                    "parent_studio": {"id": parent_missing_id} if parent_missing_id else None,
                    "tags": [],
                    "urls": studio_input.get("urls") or [],
                    "aliases": studio_input.get("aliases") or [],
                    "details": studio_input.get("details") or "",
                }
                if missing_by_stash_id is not None and local_sid:
                    missing_by_stash_id[local_sid] = created_record
                if missing_by_name is not None:
                    missing_by_name.setdefault(
                        created_record["name"].casefold(), []
                    ).append(created_record)
            self.logger.info(
                f"Studio created from local Stash: {studio_input.get('name', local_studio.get('name'))}"
            )
            return missing_id
        return None

    def get_or_create_studio_by_stash_id(
        self,
        studio,
        parent_studio_id: int | None = None,
        stashbox_parent: dict[str, Any] | None = None,
    ):
        stash_id = studio["id"]
        studio_name = studio["name"]
        cached_id = self._missing_studio_id_cache.get(stash_id)
        if cached_id is not None:
            return cached_id

        endpoint = self.config.get("stashboxEndpoint")
        studios = self.missing_stash_client.find_studios(
            {
                "stash_id_endpoint": {
                    "stash_id": stash_id,
                    "endpoint": endpoint,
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
            self._missing_studio_id_cache[stash_id] = studio_id
            self.logger.debug(
                f"Studio found with stash ID {stash_id} with ID: {studio_id}"
            )
            return studio_id

        local_studio = (
            self.local_stash_client.find_studio_by_stash_id(endpoint, stash_id)
            if endpoint
            else None
        )
        if isinstance(local_studio, dict):
            effective_parent_id = parent_studio_id
            local_parent = local_studio.get("parent_studio")
            if isinstance(local_parent, dict) and local_parent.get("id") is not None:
                visiting = (
                    {str(local_studio["id"])}
                    if local_studio.get("id") is not None
                    else set()
                )
                effective_parent_id = self._ensure_local_studio_in_missing_stash(
                    local_parent["id"],
                    visiting=visiting,
                )
            elif effective_parent_id is None and stashbox_parent:
                effective_parent_id = self.get_or_create_studio_by_stash_id(
                    stashbox_parent
                )

            studio_create_input = self._convert_local_studio_to_missing_stash_input(
                local_studio, stash_id, parent_studio_id=effective_parent_id
            )
            studio_create_input.setdefault("name", studio_name)
            self.logger.debug(
                f"Creating studio from local Stash: {studio_create_input['name']}"
            )
            created_studio = self.missing_stash_client.create_studio(
                studio_create_input
            )
            if created_studio:
                studio_id = created_studio["id"]
                self._missing_studio_id_cache[stash_id] = studio_id
                self.logger.info(
                    f"Studio created from local Stash: {studio_create_input['name']}"
                )
                return studio_id
            self.logger.warning(
                f"Failed to create studio '{studio_create_input['name']}' from local Stash; "
                f"falling back to Stashbox data."
            )

        if parent_studio_id is None and stashbox_parent:
            parent_studio_id = self.get_or_create_studio_by_stash_id(stashbox_parent)

        studio_create_input = {
            "name": studio_name,
            "stash_ids": [
                {"stash_id": stash_id, "endpoint": endpoint}
            ],
        }

        if parent_studio_id:
            studio_create_input["parent_id"] = parent_studio_id

        studio_image = self.stashbox_client.query_studio_image(stash_id)
        if isinstance(studio_image, str) and studio_image:
            studio_create_input["image"] = studio_image

        self.logger.debug(f"Creating studio: {studio_name}")
        created_studio = self.missing_stash_client.create_studio(studio_create_input)
        if created_studio:
            studio_id = created_studio["id"]
            self._missing_studio_id_cache[stash_id] = studio_id
            self.logger.info(f"Studio created: {studio_name}")
            return studio_id

        self.logger.error(f"Failed to create studio '{studio_name}'")
        return None

    def _performer_sync_cache_key(self, performer_stash_id: str) -> str:
        address = getattr(self.missing_stash_client, "address", "default")
        return f"{address}|{performer_stash_id}"

    def _is_performer_unchanged(
        self,
        performer_stash_id: str,
        existing_performer: dict[str, Any],
        local_updated_at: str | None,
    ) -> bool:
        if not local_updated_at:
            return False

        endpoint = self.config.get("stashboxEndpoint")
        missing_id = existing_performer.get("id")
        if self._cache is not None and endpoint:
            hit, cached = self._cache.get_metadata(
                endpoint,
                "performer_sync",
                self._performer_sync_cache_key(performer_stash_id),
                ttl_seconds=None,
            )
            return (
                hit
                and isinstance(cached, dict)
                and cached.get("missing_id") is not None
                and missing_id is not None
                and str(cached["missing_id"]) == str(missing_id)
                and isinstance(cached.get("local_updated_at"), str)
                and bool(cached["local_updated_at"])
                and _is_timestamp_up_to_date(local_updated_at, cached["local_updated_at"])
            )

        missing_updated_at = existing_performer.get("updated_at")
        return (
            isinstance(missing_updated_at, str)
            and bool(missing_updated_at)
            and _is_timestamp_up_to_date(local_updated_at, missing_updated_at)
        )

    def _record_performer_synced(
        self,
        performer_stash_id: str,
        missing_id: Any,
        local_updated_at: str | None,
    ) -> None:
        endpoint = self.config.get("stashboxEndpoint")
        if (
            self._cache is not None
            and endpoint
            and missing_id is not None
            and local_updated_at
        ):
            self._cache.set_metadata(
                endpoint,
                "performer_sync",
                self._performer_sync_cache_key(performer_stash_id),
                {"missing_id": str(missing_id), "local_updated_at": local_updated_at},
                time.time(),
            )

    def _lookup_performers_by_stash_ids(
        self,
        stash_ids: list[str],
        fetch_batch: Callable[[list[str]], list[dict[str, Any]]],
        debug_prefix: str,
        progress_label: str,
    ) -> dict[str, dict[str, Any]]:
        unique_ids = list(dict.fromkeys(sid for sid in stash_ids if sid))
        if not unique_ids:
            return {}

        endpoint = self.config.get("stashboxEndpoint")
        if not endpoint:
            return {}

        by_stash_id: dict[str, dict[str, Any]] = {}
        total_ids = len(unique_ids)
        last_log = self._clock()
        for idx in range(0, total_ids, PERFORMERS_PER_PAGE):
            chunk = unique_ids[idx : idx + PERFORMERS_PER_PAGE]
            chunk_set = set(chunk)
            found = fetch_batch(chunk)
            for performer in found:
                if not isinstance(performer, dict):
                    continue
                for sid_entry in performer.get("stash_ids") or []:
                    if not isinstance(sid_entry, dict) or sid_entry.get("endpoint") != endpoint:
                        continue
                    sid = sid_entry.get("stash_id")
                    if sid not in chunk_set:
                        continue
                    existing = by_stash_id.get(sid)
                    if existing is None:
                        by_stash_id[sid] = performer
                    elif existing.get("id") != performer.get("id"):
                        self.logger.warning(
                            f"Multiple performers found with stash ID {sid}. Using the first one."
                        )

            checked = min(idx + len(chunk), total_ids)
            self.logger.debug(
                f"{debug_prefix}: checked {checked}/{total_ids} stash ID(s) "
                f"({len(by_stash_id)} matched)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"{progress_label}: {checked}/{total_ids} checked...",
            )

        return by_stash_id

    def _lookup_missing_performers_by_stash_ids(
        self, stash_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        return self._lookup_performers_by_stash_ids(
            stash_ids,
            self.missing_stash_client.find_performers_by_stash_ids,
            "Bulk missing Stash performer lookup",
            "Looking up performers in missing Stash",
        )

    def _lookup_local_performers_by_stash_ids(
        self, stash_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        endpoint = self.config.get("stashboxEndpoint")
        if not endpoint:
            return {}
        return self._lookup_performers_by_stash_ids(
            stash_ids,
            lambda chunk: self.local_stash_client.find_performers_by_stash_ids(endpoint, chunk),
            "Bulk local Stash performer lookup",
            "Looking up performers in local Stash",
        )

    def _sync_missing_performer(
        self,
        local_performer: Any,
        performer_stash_id: str,
        existing_performer: Any = _UNSET,
        fallback_image_url: str | None = None,
    ) -> tuple[int | None, str]:
        if existing_performer is _UNSET:
            existing_performers = self.missing_stash_client.find_performers_by_stash_id(
                performer_stash_id
            )
            if existing_performers:
                if len(existing_performers) > 1:
                    self.logger.warning(
                        f"Multiple performers found with stash ID {performer_stash_id}. Using the first one."
                    )
                existing_performer = existing_performers[0]
            else:
                existing_performer = None

        performer_name = local_performer.get("name", "Unknown")
        local_updated_at = local_performer.get("updated_at")

        if existing_performer is not None:
            performer_id = existing_performer["id"]
            if self._is_performer_unchanged(
                performer_stash_id, existing_performer, local_updated_at
            ):
                self.logger.debug(
                    f"Performer {performer_name}: Unchanged since last sync "
                    f"(missing Stash ID {performer_id}); skipping update."
                )
                return performer_id, "unchanged"

            self.logger.debug(
                f"Performer {performer_name}: Updating missing Stash ID {performer_id} "
                f"(Stash ID {performer_stash_id})."
            )
            performer_input = self._convert_local_performer_to_missing_stash_input(
                local_performer,
                fallback_image_url=fallback_image_url,
            )
            performer_input["id"] = performer_id
            if performer_input.get("custom_fields"):
                performer_input["custom_fields"] = {
                    "full": performer_input["custom_fields"]
                }
            updated = self.missing_stash_client.update_performer(performer_input)
            if updated is not None:
                self._record_performer_synced(
                    performer_stash_id, performer_id, local_updated_at
                )
            return performer_id, "updated"

        performer_input = self._convert_local_performer_to_missing_stash_input(
            local_performer,
            fallback_image_url=fallback_image_url,
        )
        performer = self.missing_stash_client.create_performer(performer_input)
        if performer:
            self.logger.info(
                f"Performer created: {performer_input['name']} (stashbox ID: {performer_stash_id})"
            )
            self._record_performer_synced(
                performer_stash_id, performer["id"], local_updated_at
            )
            return performer["id"], "created"
        self.logger.error(f"Failed to create performer '{performer_input['name']}'")
        return None, "failed"

    def get_or_create_missing_performer(
        self,
        local_performer: Any,
        performer_stash_id: str,
        existing_performer: Any = _UNSET,
    ) -> int | None:
        performer_id, _ = self._sync_missing_performer(
            local_performer, performer_stash_id, existing_performer=existing_performer
        )
        return performer_id

    def _convert_local_performer_to_missing_stash_input(
        self,
        local_performer: dict[str, Any],
        fallback_image_url: str | None = None,
    ):
        # Use deepcopy to avoid mutating nested structures in the original performer object
        performer_input = copy.deepcopy(local_performer)
        del performer_input["id"]

        tag_ids = [
            self._get_missing_tag_id(
                tag["name"], stash_ids=self._extract_tag_stash_ids(tag)
            )
            for tag in performer_input.get("tags") or []
        ]
        performer_input["tag_ids"] = tag_ids

        if not performer_input.get("image"):
            image_path = local_performer.get("image_path")
            if isinstance(image_path, str) and image_path and not (
                fallback_image_url and _is_default_stash_image_url(image_path)
            ):
                image_data = self.local_stash_client.download_performer_image(
                    local_performer
                )
                if isinstance(image_data, str) and image_data:
                    performer_input["image"] = image_data
            if not performer_input.get("image") and fallback_image_url:
                performer_input["image"] = fallback_image_url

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
        selected_performer_tag_ids = self._resolve_tag_ids()
        if not selected_performer_tag_ids:
            self.logger.warning("No valid tags found for performer selection.")
            return []

        performers = []
        page = 1
        last_log = self._clock()
        self.logger.debug("Searching for local tagged performers...")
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
            last_log = self._maybe_log_progress(
                last_log,
                f"Loading selected local performers: page {page} ({len(performers)} found)...",
            )
            if len(result) < PERFORMERS_PER_PAGE:
                break
            page += 1

        return performers

    def process_performers(
        self,
        run_cleanup: bool = True,
        prune_orphans: bool = True,
        cleared_orphan_candidates: set[str] | None = None,
        existing_missing_scenes: list[dict[str, Any]] | None = None,
        known_missing_performers_by_stash_id: dict[str, int] | None = None,
        progress_range: tuple[float, float] | None = (0.0, 1.0),
        run_fingerprint_tagging: bool = True,
        fingerprint_scenes_collector: list[dict] | None = None,
    ):
        self._report_progress(0.0, progress_range)
        selected_local_performers = self.find_selected_local_performers()
        if not selected_local_performers:
            self.logger.info("No performers found with configured tags.")
            self._sync_existing_scene_provenance(
                "performer",
                {},
                existing_missing_scenes=existing_missing_scenes,
                prune_orphans=prune_orphans,
                cleared_orphan_candidates=cleared_orphan_candidates,
                progress_range=self._subrange(progress_range, 0.85, 0.95),
            )
            if run_cleanup:
                self._cleanup_duplicate_missing_scenes()
            self._report_progress(1.0, progress_range)
            return

        performer_pairs: list[tuple[dict, str]] = []
        endpoint = self.config.get("stashboxEndpoint")

        for local_performer in selected_local_performers:
            local_performer_name = local_performer["name"]
            performer_stash_id = self._get_stash_id(local_performer)
            if not performer_stash_id:
                self.logger.warning(
                    f"Performer {local_performer_name} does not have a Stashbox ID for endpoint {endpoint}. Skipping..."
                )
                continue
            performer_pairs.append((local_performer, performer_stash_id))

        if not performer_pairs:
            self.logger.info("No performers with valid Stashbox IDs found.")
            self._sync_existing_scene_provenance(
                "performer",
                {},
                existing_missing_scenes=existing_missing_scenes,
                prune_orphans=prune_orphans,
                cleared_orphan_candidates=cleared_orphan_candidates,
                progress_range=self._subrange(progress_range, 0.85, 0.95),
            )
            if run_cleanup:
                self._cleanup_duplicate_missing_scenes()
            self._report_progress(1.0, progress_range)
            return

        total_local = len(performer_pairs)
        self.logger.info(
            f"Found {total_local} local performer(s) with stashbox ID; syncing performers to missing Stash..."
        )

        performer_stash_ids = [stash_id for _, stash_id in performer_pairs]
        existing_by_stash_id = self._lookup_missing_performers_by_stash_ids(
            performer_stash_ids
        )

        missing_performers_by_stash_id = {}
        created_count = 0
        updated_count = 0
        unchanged_count = 0
        last_log = self._clock()
        sync_progress_range = self._subrange(progress_range, 0.0, 0.15)
        sync_progress_step = max(1, total_local // 25)
        for idx, (local_performer, performer_stash_id) in enumerate(
            performer_pairs, start=1
        ):
            missing_performer_id, action = self._sync_missing_performer(
                local_performer,
                performer_stash_id,
                existing_performer=existing_by_stash_id.get(performer_stash_id),
            )
            missing_performers_by_stash_id[performer_stash_id] = missing_performer_id
            if action == "created":
                created_count += 1
            elif action == "updated":
                updated_count += 1
            elif action == "unchanged":
                unchanged_count += 1
            if (
                action in ("created", "updated")
                or idx % sync_progress_step == 0
                or idx == total_local
            ):
                self._report_progress(idx / total_local, sync_progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Syncing performers to missing Stash: {idx}/{total_local} processed "
                f"({created_count} created, {updated_count} updated, {unchanged_count} unchanged)...",
            )
        self._report_progress(1.0, sync_progress_range)

        if known_missing_performers_by_stash_id is not None:
            known_missing_performers_by_stash_id.update(
                {k: v for k, v in missing_performers_by_stash_id.items() if v is not None}
            )

        self.logger.info(f"Querying scenes for {len(performer_stash_ids)} performer(s)...")
        scenes_by_performer = self.stashbox_client.query_scenes_by_performers(
            performer_stash_ids
        )
        self._report_progress(0.20, progress_range)

        provenance_enabled = self._is_provenance_enabled()
        all_stashbox_scenes: list[dict] = []
        provenance_entries_by_scene: dict[str, list[tuple[str, list[str]]]] = {}
        for local_performer, performer_stash_id in performer_pairs:
            perf_scenes = scenes_by_performer.get(performer_stash_id) or []
            all_stashbox_scenes.extend(perf_scenes)
            if provenance_enabled:
                triggers = self._matching_configured_tags(local_performer)
                for scene in perf_scenes:
                    provenance_entries_by_scene.setdefault(scene["id"], []).append(
                        (local_performer["name"], triggers)
                    )

        unique_scenes = self._deduplicate_scenes(all_stashbox_scenes)
        self.logger.info(f"Found {len(unique_scenes)} unique scenes from stashbox.")

        filtered_scenes = self._filter_scenes_by_tags(unique_scenes)

        provenance_by_scene_id: dict[str, str] = {}
        if provenance_enabled:
            filtered_scene_ids = {scene["id"] for scene in filtered_scenes}
            provenance_by_scene_id = {
                sid: format_provenance_value(entries)
                for sid, entries in provenance_entries_by_scene.items()
                if sid in filtered_scene_ids
            }

        self.logger.info(
            f"Comparing {len(filtered_scenes)} scene(s) against local and missing Stash..."
        )
        if existing_missing_scenes is None:
            existing_missing_scenes = self._load_existing_missing_scenes()
        missing_scenes = self._find_missing_scenes(
            filtered_scenes, existing_missing_scenes
        )
        self.logger.info(f"Found {len(missing_scenes)} new missing scenes to create.")
        self._report_progress(0.25, progress_range)

        ensured_performers = self._ensure_performers_for_scenes(
            missing_scenes,
            known_missing_performers_by_stash_id=missing_performers_by_stash_id,
            progress_range=self._subrange(progress_range, 0.25, 0.35),
        )
        missing_performers_by_stash_id.update(ensured_performers)
        if known_missing_performers_by_stash_id is not None:
            known_missing_performers_by_stash_id.update(
                {k: v for k, v in ensured_performers.items() if v is not None}
            )

        created_ids = self._create_missing_scenes(
            missing_scenes,
            missing_performers_by_stash_id,
            provenance_source="performer",
            provenance_by_scene_id=provenance_by_scene_id,
            skip_existence_check=True,
            existing_missing_scenes=existing_missing_scenes,
            progress_range=self._subrange(progress_range, 0.35, 0.85),
        )
        self._sync_existing_scene_provenance(
            "performer",
            provenance_by_scene_id,
            existing_missing_scenes=existing_missing_scenes,
            prune_orphans=prune_orphans,
            cleared_orphan_candidates=cleared_orphan_candidates,
            progress_range=self._subrange(progress_range, 0.85, 0.95),
        )
        if self._is_fingerprint_tagging_enabled():
            target_scenes = self._collect_unmatched_stashbox_scenes(
                filtered_scenes, missing_scenes, existing_missing_scenes
            )
            if fingerprint_scenes_collector is not None:
                fingerprint_scenes_collector.extend(target_scenes)
            elif run_fingerprint_tagging:
                self._tag_unmatched_local_scenes_by_fingerprint(target_scenes)
        if run_cleanup:
            self._cleanup_duplicate_missing_scenes()
        self._report_progress(1.0, progress_range)
        self._log_process_summary("Performers", len(created_ids))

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

    def _find_local_scene_stash_ids(self, candidate_stash_ids: list[str]) -> set[str]:
        """Look up which candidate stash_ids already exist in local primary Stash."""
        unique_ids = list(dict.fromkeys(sid for sid in candidate_stash_ids if sid))
        if not unique_ids:
            return set()

        endpoint = self.config.get("stashboxEndpoint")
        if not endpoint:
            return set()

        matched: set[str] = set()
        total_ids = len(unique_ids)
        last_log = self._clock()
        try:
            for idx in range(0, total_ids, LOCAL_SCENES_PER_PAGE):
                chunk = unique_ids[idx : idx + LOCAL_SCENES_PER_PAGE]
                for scene in self.local_stash_client.find_scenes_by_stash_ids(
                    endpoint, chunk
                ):
                    if not isinstance(scene, dict):
                        continue
                    sid = self._get_stash_id(scene)
                    if sid:
                        matched.add(sid)
                checked = min(idx + len(chunk), total_ids)
                self.logger.debug(
                    f"Checking local Stash scenes: {checked}/{total_ids} candidate(s) checked "
                    f"({len(matched)} already owned)."
                )
                last_log = self._maybe_log_progress(
                    last_log,
                    f"Checking local Stash for owned scenes: {checked}/{total_ids} candidate(s) checked ({len(matched)} owned)...",
                )
            return matched
        except Exception as exc:
            self.logger.warning(
                f"Targeted local scene lookup failed ({exc}); falling back to loading all local scenes."
            )
            return {
                sid
                for scene in self.local_stash_client.find_all_scenes()
                if isinstance(scene, dict) and (sid := self._get_stash_id(scene))
            }

    def _find_missing_scenes(
        self, filtered_scenes: list, existing_missing_scenes: list
    ) -> list:
        existing_missing_ids = {
            sid for s in existing_missing_scenes if (sid := self._get_stash_id(s))
        }
        candidates = [
            scene
            for scene in filtered_scenes
            if scene["id"] not in existing_missing_ids
        ]
        local_matched_ids = self._find_local_scene_stash_ids(
            [scene["id"] for scene in candidates]
        )
        return [
            scene for scene in candidates if scene["id"] not in local_matched_ids
        ]

    def _create_missing_scenes(
        self,
        missing_scenes,
        missing_performers_by_stash_id: dict[str, int],
        provenance_source: str | None = None,
        provenance_by_scene_id: dict[str, str] | None = None,
        skip_existence_check: bool = False,
        existing_missing_scenes: list[dict[str, Any]] | None = None,
        progress_range: tuple[float, float] | None = (0.0, 1.0),
    ) -> list[str]:
        total_scenes = len(missing_scenes)
        if total_scenes == 0:
            self._report_progress(1.0, progress_range)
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

            scene_performer_stash_ids = [
                scene_performer["performer"]["id"]
                for scene_performer in (scene.get("performers") or [])
            ]
            missing_performer_ids = [
                missing_performers_by_stash_id.get(sid)
                for sid in scene_performer_stash_ids
                if missing_performers_by_stash_id.get(sid) is not None
            ]

            if not skip_existence_check:
                # Check if scene already exists by stash_id (handles scenes created by another mode or missing performer links)
                existing_scenes = self.missing_stash_client.find_scenes_by_stash_id(
                    stash_id
                )
                if existing_scenes:
                    existing_scene = existing_scenes[0]
                    if (
                        isinstance(existing_scene, dict)
                        and isinstance(existing_scene.get("performers"), list)
                        and missing_performer_ids
                    ):
                        existing_performer_ids: list[Any] = []
                        seen_performer_id_strs: set[str] = set()
                        for perf in existing_scene["performers"]:
                            if isinstance(perf, dict) and perf.get("id") is not None:
                                pid = perf["id"]
                                pid_str = str(pid)
                                if pid_str not in seen_performer_id_strs:
                                    seen_performer_id_strs.add(pid_str)
                                    existing_performer_ids.append(pid)
                        added_ids = [
                            pid
                            for pid in missing_performer_ids
                            if str(pid) not in seen_performer_id_strs
                        ]
                        if added_ids:
                            merged_ids = [*existing_performer_ids, *added_ids]
                            self.missing_stash_client.update_scene(
                                {"id": existing_scene["id"], "performer_ids": merged_ids}
                            )
                            self.logger.debug(
                                f"Attached {len(added_ids)} performer(s) to existing missing scene "
                                f"'{scene['title']}' (ID: {existing_scene['id']})."
                            )

                    self.logger.debug(
                        f"Scene {scene['title']} already exists with stash_id {stash_id}. Skipping..."
                    )
                    skipped_count += 1
                    self._report_progress(idx / total_scenes, progress_range)
                    last_log = self._maybe_log_progress(
                        last_log,
                        f"Creating missing scenes: {idx}/{total_scenes} processed "
                        f"({len(created_ids)} created, {skipped_count} skipped)...",
                    )
                    continue

            studio = scene.get("studio")
            scene_studio_id = (
                self.get_or_create_studio_by_stash_id(
                    studio, stashbox_parent=studio.get("parent")
                )
                if studio
                else None
            )

            created_scene_id = self.create_scene(
                scene,
                missing_performer_ids,
                scene_studio_id,
                provenance_source=provenance_source,
                provenance_value=(provenance_by_scene_id or {}).get(stash_id),
                created_scenes_out=existing_missing_scenes,
            )
            if created_scene_id:
                self.logger.info(
                    f"Scene {scene['title']} (ID: {created_scene_id}) created"
                )
                created_ids.append(scene["id"])
            self._report_progress(idx / total_scenes, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Creating missing scenes: {idx}/{total_scenes} processed "
                f"({len(created_ids)} created, {skipped_count} skipped)...",
            )
        return created_ids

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
                destroyed = self._cleanup_duplicate_missing_scenes_incremental(
                    endpoint, watermark_key, watermark
                )
                self._cleanup_matched_needs_match_tags()
                return destroyed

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
        self._cleanup_matched_needs_match_tags()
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

    def _ensure_performers_for_scenes(
        self,
        scenes: list,
        known_missing_performers_by_stash_id: dict[str, int] | None = None,
        progress_range: tuple[float, float] | None = None,
    ) -> dict[str, int]:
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

        if not unique_performers:
            self._report_progress(1.0, progress_range)
            return {}

        missing_performers_by_stash_id: dict[str, int] = {}
        unknown_performers: list[tuple[str, dict]] = []
        for performer_stash_id, performer in unique_performers:
            known_id = (
                known_missing_performers_by_stash_id.get(performer_stash_id)
                if known_missing_performers_by_stash_id is not None
                else None
            )
            if known_id is not None:
                missing_performers_by_stash_id[performer_stash_id] = known_id
            else:
                unknown_performers.append((performer_stash_id, performer))

        if not unknown_performers:
            self._report_progress(1.0, progress_range)
            return missing_performers_by_stash_id

        total = len(unknown_performers)
        self.logger.info(f"Ensuring {total} unique performer(s) exist in missing Stash...")
        existing_by_stash_id = self._lookup_missing_performers_by_stash_ids(
            [performer_stash_id for performer_stash_id, _ in unknown_performers]
        )

        performers_to_create: list[tuple[str, dict]] = []
        existing_count = 0
        for performer_stash_id, performer in unknown_performers:
            existing = existing_by_stash_id.get(performer_stash_id)
            if existing is not None:
                missing_performers_by_stash_id[performer_stash_id] = existing["id"]
                existing_count += 1
            else:
                performers_to_create.append((performer_stash_id, performer))

        if existing_count > 0:
            self._report_progress(existing_count / total, progress_range)

        local_by_stash_id: dict[str, dict[str, Any]] = {}
        if performers_to_create:
            local_by_stash_id = self._lookup_local_performers_by_stash_ids(
                [performer_stash_id for performer_stash_id, _ in performers_to_create]
            )

        created_local_count = 0
        created_stashbox_count = 0
        processed = existing_count
        progress_step = max(1, total // 20)
        last_log = self._clock()
        for create_idx, (performer_stash_id, performer) in enumerate(performers_to_create, start=1):
            processed += 1
            performer_name = performer.get("name", "Unknown")
            stashbox_image_url = (
                performer["images"][0].get("url") if performer.get("images") else None
            )
            missing_id: int | None = None
            local_performer = local_by_stash_id.get(performer_stash_id)
            if local_performer is not None:
                self.logger.debug(
                    f"Creating missing performer {create_idx}/{total}: "
                    f"{performer_name} ({performer_stash_id}) from local Stash"
                )
                missing_id, _ = self._sync_missing_performer(
                    local_performer,
                    performer_stash_id,
                    existing_performer=None,
                    fallback_image_url=stashbox_image_url,
                )
                if missing_id is not None:
                    created_local_count += 1
                else:
                    self.logger.warning(
                        f"Failed to create performer {performer_name} ({performer_stash_id}) "
                        f"from local Stash; falling back to Stashbox data."
                    )

            if missing_id is None:
                self.logger.debug(
                    f"Creating missing performer {create_idx}/{total}: "
                    f"{performer_name} ({performer_stash_id}) from Stashbox"
                )
                missing_id = self._get_or_create_missing_performer_from_stashbox(
                    performer, performer_stash_id, existing_performer=None
                )
                if missing_id is not None:
                    created_stashbox_count += 1

            if missing_id is not None:
                missing_performers_by_stash_id[performer_stash_id] = missing_id

            if processed % progress_step == 0 or processed == total:
                self._report_progress(processed / total, progress_range)
            created_total = created_local_count + created_stashbox_count
            last_log = self._maybe_log_progress(
                last_log,
                f"Ensuring performers in missing Stash: {processed}/{total} checked "
                f"({existing_count} existing, {created_total} created)...",
            )

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Ensured {len(missing_performers_by_stash_id)}/{len(unique_performers)} "
            f"performer(s) in missing Stash ({existing_count} existing, "
            f"{created_local_count} created from local Stash, "
            f"{created_stashbox_count} created from Stashbox)."
        )
        return missing_performers_by_stash_id

    def _get_or_create_missing_performer_from_stashbox(
        self,
        stashbox_performer: dict,
        performer_stash_id: str,
        existing_performer: Any = _UNSET,
    ) -> int | None:
        """Find or create a performer in missing Stash from stashbox performer data."""
        if existing_performer is _UNSET:
            existing_performers = self.missing_stash_client.find_performers_by_stash_id(
                performer_stash_id
            )
            if existing_performers:
                return existing_performers[0]["id"]
        elif existing_performer is not None:
            return existing_performer["id"]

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
        selected_tags = self._get_selection_tags()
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

    def _ensure_local_tag_in_missing_stash(
        self,
        local_tag_or_id: dict[str, Any] | int | str,
        visiting: set[str] | None = None,
        local_by_id: dict[str, dict[str, Any]] | None = None,
        missing_by_stash_id: dict[str, dict[str, Any]] | None = None,
        missing_by_name: dict[str, list[dict[str, Any]]] | None = None,
        resolved_local_ids: dict[str, Any] | None = None,
    ) -> Any | None:
        if visiting is None:
            visiting = set()

        local_tag: dict[str, Any] | None
        if isinstance(local_tag_or_id, dict):
            local_tag = local_tag_or_id
            local_id = local_tag.get("id")
        else:
            local_id = local_tag_or_id
            local_id_str = str(local_id)
            if resolved_local_ids is not None and local_id_str in resolved_local_ids:
                return resolved_local_ids[local_id_str]
            if local_by_id is not None and local_id_str in local_by_id:
                local_tag = local_by_id[local_id_str]
            else:
                fetched = self.local_stash_client.find_tag_by_id(local_id)
                local_tag = fetched if isinstance(fetched, dict) else None

        if not isinstance(local_tag, dict):
            return None

        local_id = local_tag.get("id")
        local_id_str = str(local_id) if local_id is not None else None
        if local_id_str is not None:
            if resolved_local_ids is not None and local_id_str in resolved_local_ids:
                return resolved_local_ids[local_id_str]
            if local_id_str in visiting:
                self.logger.warning(
                    f"Detected tag hierarchy cycle involving '{local_tag.get('name')}'; skipping parent link."
                )
                return None

        local_sid = self._get_stash_id(local_tag)
        existing_missing = self._find_missing_tag_match(
            local_tag,
            missing_by_stash_id=missing_by_stash_id,
            missing_by_name=missing_by_name,
        )
        if existing_missing is not None:
            missing_id = existing_missing["id"]
            if resolved_local_ids is not None and local_id_str is not None:
                resolved_local_ids[local_id_str] = missing_id
            return missing_id

        next_visiting = set(visiting)
        if local_id_str is not None:
            next_visiting.add(local_id_str)

        parent_ids: list[Any] = []
        seen_parent_strs: set[str] = set()
        for local_parent in local_tag.get("parents") or []:
            if not isinstance(local_parent, dict) or local_parent.get("id") is None:
                continue
            parent_missing_id = self._ensure_local_tag_in_missing_stash(
                local_parent["id"],
                visiting=next_visiting,
                local_by_id=local_by_id,
                missing_by_stash_id=missing_by_stash_id,
                missing_by_name=missing_by_name,
                resolved_local_ids=resolved_local_ids,
            )
            if parent_missing_id is not None and str(parent_missing_id) not in seen_parent_strs:
                seen_parent_strs.add(str(parent_missing_id))
                parent_ids.append(parent_missing_id)

        tag_name = local_tag.get("name")
        if not isinstance(tag_name, str) or not tag_name:
            return None

        tag_create_input: dict[str, Any] = {
            "name": tag_name,
            "sort_name": local_tag.get("sort_name") or "",
            "aliases": list(local_tag.get("aliases") or []),
            "description": local_tag.get("description") or "",
        }
        copied_stash_ids = _merge_stash_ids(local_tag.get("stash_ids"))
        if copied_stash_ids:
            tag_create_input["stash_ids"] = copied_stash_ids
        if parent_ids:
            tag_create_input["parent_ids"] = parent_ids

        created_tag = self.missing_stash_client.create_tag(tag_create_input)
        if isinstance(created_tag, dict) and created_tag.get("id") is not None:
            missing_id = created_tag["id"]
            self._missing_tag_id_cache[tag_name.casefold()] = missing_id
            if resolved_local_ids is not None and local_id_str is not None:
                resolved_local_ids[local_id_str] = missing_id
            created_record = {
                "id": missing_id,
                "name": tag_name,
                "sort_name": tag_create_input["sort_name"],
                "aliases": tag_create_input["aliases"],
                "description": tag_create_input["description"],
                "stash_ids": copied_stash_ids,
                "parents": [{"id": pid} for pid in parent_ids],
            }
            if missing_by_stash_id is not None and local_sid:
                missing_by_stash_id[local_sid] = created_record
            if missing_by_name is not None:
                missing_by_name.setdefault(tag_name.casefold(), []).append(created_record)
            self.logger.debug(f"Created parent tag from local Stash: {tag_name}")
            return missing_id
        return None

    def _find_missing_tag_match(
        self,
        local_tag: dict[str, Any],
        missing_by_stash_id: dict[str, dict[str, Any]] | None = None,
        missing_by_name: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        endpoint = self.config.get("stashboxEndpoint")
        local_sid = self._get_stash_id(local_tag)
        if local_sid and endpoint:
            if missing_by_stash_id is not None:
                found = missing_by_stash_id.get(local_sid)
                if found is not None:
                    return found
            else:
                found_tags = self.missing_stash_client.find_tags_by_stash_id(endpoint, local_sid)
                if isinstance(found_tags, list) and found_tags and isinstance(found_tags[0], dict):
                    return found_tags[0]

        name = local_tag.get("name")
        if not isinstance(name, str) or not name:
            return None
        name_lower = name.casefold()
        candidates: list[dict[str, Any]] = []
        if missing_by_name is not None:
            candidates = missing_by_name.get(name_lower, [])
        else:
            found_by_name = self.missing_stash_client.find_tag_by_name_for_sync(name)
            if isinstance(found_by_name, dict) and (found_by_name.get("name") or "").casefold() == name_lower:
                candidates = [found_by_name]

        for candidate in candidates:
            if not self._missing_item_conflicts_with_local(candidate, local_sid):
                return candidate
        return None

    def _build_studio_update_payload(
        self,
        local_studio: dict[str, Any],
        missing_studio: dict[str, Any],
        resolved_parent_id: Any | None,
        force_image_sync: bool,
    ) -> dict[str, Any] | None:
        desired_name = local_studio.get("name") or missing_studio.get("name") or ""
        desired_urls = list(local_studio.get("urls") or [])
        desired_aliases = list(local_studio.get("aliases") or [])
        desired_details = local_studio.get("details") or ""
        desired_stash_ids = _merge_stash_ids(
            local_studio.get("stash_ids"), missing_studio.get("stash_ids")
        )

        desired_tag_ids: list[Any] = []
        seen_tag_id_strs: set[str] = set()
        for tag in local_studio.get("tags") or []:
            if not isinstance(tag, dict) or not tag.get("name"):
                continue
            tid = self._get_missing_tag_id(
                tag["name"], stash_ids=self._extract_tag_stash_ids(tag)
            )
            if str(tid) not in seen_tag_id_strs:
                seen_tag_id_strs.add(str(tid))
                desired_tag_ids.append(tid)

        current_name = missing_studio.get("name") or ""
        current_urls = list(missing_studio.get("urls") or [])
        current_aliases = list(missing_studio.get("aliases") or [])
        current_details = missing_studio.get("details") or ""
        current_parent_id = (missing_studio.get("parent_studio") or {}).get("id")
        current_parent_cmp = str(current_parent_id) if current_parent_id is not None else None
        desired_parent_cmp = str(resolved_parent_id) if resolved_parent_id is not None else None
        current_stash_pairs = {
            (e["endpoint"], e["stash_id"])
            for e in _merge_stash_ids(missing_studio.get("stash_ids"))
        }
        desired_stash_pairs = {(e["endpoint"], e["stash_id"]) for e in desired_stash_ids}
        current_tag_strs = {
            str(tag["id"])
            for tag in (missing_studio.get("tags") or [])
            if isinstance(tag, dict) and tag.get("id") is not None
        }

        non_image_changed = any(
            [
                desired_name != current_name,
                desired_urls != current_urls,
                desired_aliases != current_aliases,
                desired_details != current_details,
                desired_parent_cmp != current_parent_cmp,
                desired_stash_pairs != current_stash_pairs,
                seen_tag_id_strs != current_tag_strs,
            ]
        )

        local_img_path = local_studio.get("image_path")
        has_local_img = (
            isinstance(local_img_path, str)
            and bool(local_img_path)
            and not _is_default_stash_image_url(local_img_path)
        )
        missing_img_path = missing_studio.get("image_path")
        missing_needs_img = (
            not isinstance(missing_img_path, str)
            or not missing_img_path
            or _is_default_stash_image_url(missing_img_path)
        )
        should_sync_image = has_local_img and (force_image_sync or missing_needs_img)

        if not non_image_changed and not should_sync_image:
            return None

        image_data: str | None = None
        if should_sync_image:
            downloaded = self.local_stash_client.download_studio_image(local_studio)
            if isinstance(downloaded, str) and downloaded:
                image_data = downloaded
            elif not non_image_changed:
                return None

        payload: dict[str, Any] = {
            "id": missing_studio["id"],
            "name": desired_name,
            "urls": desired_urls,
            "aliases": desired_aliases,
            "details": desired_details,
            "stash_ids": desired_stash_ids,
            "tag_ids": desired_tag_ids,
        }
        if resolved_parent_id is not None or current_parent_id is not None:
            payload["parent_id"] = resolved_parent_id
        if image_data is not None:
            payload["image"] = image_data
        return payload

    def _sync_single_local_studio(
        self,
        local_studio: dict[str, Any],
        missing_studio: dict[str, Any],
        force_image_sync: bool,
        local_by_id: dict[str, dict[str, Any]] | None = None,
        missing_by_stash_id: dict[str, dict[str, Any]] | None = None,
        missing_by_name: dict[str, list[dict[str, Any]]] | None = None,
        resolved_local_ids: dict[str, int] | None = None,
    ) -> bool:
        resolved_parent_id: Any | None = None
        local_parent = local_studio.get("parent_studio")
        if isinstance(local_parent, dict) and local_parent.get("id") is not None:
            visiting = (
                {str(local_studio["id"])}
                if local_studio.get("id") is not None
                else set()
            )
            resolved_parent_id = self._ensure_local_studio_in_missing_stash(
                local_parent["id"],
                visiting=visiting,
                local_by_id=local_by_id,
                missing_by_stash_id=missing_by_stash_id,
                missing_by_name=missing_by_name,
                resolved_local_ids=resolved_local_ids,
            )

        payload = self._build_studio_update_payload(
            local_studio,
            missing_studio,
            resolved_parent_id,
            force_image_sync=force_image_sync,
        )
        if payload is None:
            return False

        try:
            self.missing_stash_client.update_studio(payload)
        except Exception as exc:
            self.logger.warning(
                f"Failed to update missing studio '{missing_studio.get('name')}' (ID: {missing_studio.get('id')}): {exc}"
            )
            return False

        missing_studio["name"] = payload["name"]
        missing_studio["urls"] = payload["urls"]
        missing_studio["aliases"] = payload["aliases"]
        missing_studio["details"] = payload["details"]
        missing_studio["stash_ids"] = payload["stash_ids"]
        missing_studio["tags"] = [{"id": tid} for tid in payload["tag_ids"]]
        if "parent_id" in payload:
            missing_studio["parent_studio"] = (
                {"id": payload["parent_id"]} if payload["parent_id"] is not None else None
            )
        if "image" in payload:
            missing_studio["image_path"] = local_studio.get("image_path") or missing_studio.get("image_path")
        local_sid = self._get_stash_id(local_studio)
        if local_sid and missing_studio.get("id") is not None:
            self._missing_studio_id_cache[local_sid] = missing_studio["id"]
        self.logger.debug(
            f"Updated missing studio '{payload['name']}' (ID: {missing_studio['id']}) from local Stash."
        )
        return True

    def _sync_studios_from_local(
        self, progress_range: tuple[float, float] | None = None
    ) -> int:
        endpoint = self.config.get("stashboxEndpoint")
        watermark_key = getattr(self.missing_stash_client, "address", "default")
        if self._cache is not None and endpoint:
            hit, watermark = self._cache.get_metadata(
                endpoint,
                "local_studio_sync_watermark",
                watermark_key,
                ttl_seconds=None,
            )
            if hit and isinstance(watermark, str) and watermark:
                return self._sync_studios_from_local_incremental(
                    endpoint, watermark_key, watermark, progress_range=progress_range
                )

        initial_watermark: str | None = None
        if self._cache is not None and endpoint:
            try:
                latest = self.local_stash_client.find_studios_updated_paginated(1, 1)
                if isinstance(latest, list) and latest and isinstance(latest[0], dict):
                    initial_watermark = latest[0].get("updated_at")
            except Exception as exc:
                self.logger.debug(
                    f"Could not peek initial local studio sync watermark ({exc}); skipping watermark save."
                )

        updated_count = self._sync_studios_from_local_backfill(progress_range=progress_range)
        if self._cache is not None and endpoint and initial_watermark:
            self._cache.set_metadata(
                endpoint,
                "local_studio_sync_watermark",
                watermark_key,
                initial_watermark,
                time.time(),
            )
            self.logger.debug(f"Saved initial local studio sync watermark: {initial_watermark}")
        return updated_count

    def _sync_studios_from_local_backfill(
        self, progress_range: tuple[float, float] | None = None
    ) -> int:
        self.logger.info("Loading missing Stash studios for backfill sync...")
        raw_missing = self.missing_stash_client.find_all_studios_for_sync()
        missing_studios = (
            [s for s in raw_missing if isinstance(s, dict)]
            if isinstance(raw_missing, list)
            else []
        )
        if not missing_studios:
            self._report_progress(1.0, progress_range)
            return 0

        self.logger.info(
            f"Backfilling metadata & hierarchies across {len(missing_studios)} missing Stash studio(s)..."
        )
        local_studios: list[dict[str, Any]] = []
        page = 1
        last_log = self._clock()
        while True:
            batch = self.local_stash_client.find_studios_updated_paginated(
                page, LOCAL_STUDIOS_PER_PAGE
            )
            if not isinstance(batch, list) or not batch:
                break
            local_studios.extend(s for s in batch if isinstance(s, dict))
            self.logger.debug(
                f"Studio backfill sync: loaded local Stash page {page} ({len(local_studios)} studio(s) so far)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Studio backfill sync: loading local studios — page {page} ({len(local_studios)} loaded)...",
            )
            if len(batch) < LOCAL_STUDIOS_PER_PAGE:
                break
            page += 1

        if not local_studios:
            self._report_progress(1.0, progress_range)
            return 0

        local_by_id: dict[str, dict[str, Any]] = {}
        local_by_stash_id: dict[str, dict[str, Any]] = {}
        local_by_name: dict[str, list[dict[str, Any]]] = {}
        for studio in local_studios:
            if studio.get("id") is not None:
                local_by_id[str(studio["id"])] = studio
            sid = self._get_stash_id(studio)
            if sid and sid not in local_by_stash_id:
                local_by_stash_id[sid] = studio
            if isinstance(studio.get("name"), str) and studio["name"]:
                local_by_name.setdefault(studio["name"].casefold(), []).append(studio)

        missing_by_stash_id: dict[str, dict[str, Any]] = {}
        missing_by_name: dict[str, list[dict[str, Any]]] = {}
        resolved_local_ids: dict[str, int] = {}
        for missing_studio in missing_studios:
            sid = self._get_stash_id(missing_studio)
            if sid and sid not in missing_by_stash_id:
                missing_by_stash_id[sid] = missing_studio
            if isinstance(missing_studio.get("name"), str) and missing_studio["name"]:
                missing_by_name.setdefault(
                    missing_studio["name"].casefold(), []
                ).append(missing_studio)

        updated_count = 0
        total = len(missing_studios)
        progress_step = max(1, total // 25)
        last_log = self._clock()
        for idx, missing_studio in enumerate(missing_studios, start=1):
            missing_sid = self._get_stash_id(missing_studio)
            local_match = local_by_stash_id.get(missing_sid) if missing_sid else None
            if local_match is None and isinstance(missing_studio.get("name"), str):
                for candidate in local_by_name.get(missing_studio["name"].casefold(), []):
                    if not self._missing_item_conflicts_with_local(
                        missing_studio, self._get_stash_id(candidate)
                    ):
                        local_match = candidate
                        break
            if local_match is not None:
                if local_match.get("id") is not None and missing_studio.get("id") is not None:
                    resolved_local_ids.setdefault(
                        str(local_match["id"]), missing_studio["id"]
                    )
                if self._sync_single_local_studio(
                    local_match,
                    missing_studio,
                    force_image_sync=False,
                    local_by_id=local_by_id,
                    missing_by_stash_id=missing_by_stash_id,
                    missing_by_name=missing_by_name,
                    resolved_local_ids=resolved_local_ids,
                ):
                    updated_count += 1
            if idx % progress_step == 0 or idx == total:
                self._report_progress(idx / total, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Studio backfill sync: {idx}/{total} checked ({updated_count} updated)...",
            )

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Studio backfill sync complete: checked {total} studio(s) ({updated_count} updated)."
        )
        return updated_count

    def _sync_studios_from_local_incremental(
        self,
        endpoint: str,
        watermark_key: str,
        watermark: str,
        progress_range: tuple[float, float] | None = None,
    ) -> int:
        watermark_dt = parse_iso_timestamp(watermark)
        self.logger.info(f"Checking local studios updated since {watermark}...")
        changed_studios: list[dict[str, Any]] = []
        newest_updated_at: str | None = None
        page = 1
        reached_watermark = False
        last_log = self._clock()

        while True:
            batch = self.local_stash_client.find_studios_updated_paginated(
                page, LOCAL_STUDIOS_PER_PAGE
            )
            if not isinstance(batch, list) or not batch:
                break
            if page == 1 and isinstance(batch[0], dict):
                newest_updated_at = batch[0].get("updated_at")

            for studio in batch:
                if not isinstance(studio, dict):
                    continue
                studio_updated = studio.get("updated_at")
                if studio_updated and parse_iso_timestamp(studio_updated) < watermark_dt:
                    reached_watermark = True
                    break
                changed_studios.append(studio)

            self.logger.debug(
                f"Incremental studio sync: scanned local Stash page {page} ({len(changed_studios)} updated studio(s) so far)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Incremental studio sync: scanning local studios — page {page} ({len(changed_studios)} updated)...",
            )
            if reached_watermark or len(batch) < LOCAL_STUDIOS_PER_PAGE:
                break
            page += 1

        candidates_by_id: dict[str, dict[str, Any]] = {}
        candidate_list: list[dict[str, Any]] = []
        for studio in changed_studios:
            sid_key = str(studio.get("id")) if studio.get("id") is not None else None
            if sid_key and sid_key not in candidates_by_id:
                candidates_by_id[sid_key] = studio
                candidate_list.append(studio)
            elif sid_key is None:
                candidate_list.append(studio)

            if studio.get("child_studios") and studio.get("id") is not None:
                children = self.local_stash_client.find_child_studios(
                    studio["id"], fragment=LOCAL_STUDIO_SYNC_FRAGMENT
                )
                if isinstance(children, list):
                    for child in children:
                        if not isinstance(child, dict) or child.get("id") is None:
                            continue
                        child_key = str(child["id"])
                        if child_key not in candidates_by_id:
                            candidates_by_id[child_key] = child
                            candidate_list.append(child)

        updated_count = 0
        resolved_local_ids: dict[str, int] = {}
        total = len(candidate_list)
        if not total:
            self.logger.info(
                f"Incremental studio sync complete: no local studios updated since {watermark} (0 updated)."
            )
            self._report_progress(1.0, progress_range)
            return 0

        progress_step = max(1, total // 25)
        last_log = self._clock()
        for idx, local_studio in enumerate(candidate_list, start=1):
            missing_studio = self._find_missing_studio_match(local_studio)
            if missing_studio is not None:
                if local_studio.get("id") is not None and missing_studio.get("id") is not None:
                    resolved_local_ids.setdefault(
                        str(local_studio["id"]), missing_studio["id"]
                    )
                if self._sync_single_local_studio(
                    local_studio,
                    missing_studio,
                    force_image_sync=True,
                    local_by_id=candidates_by_id,
                    resolved_local_ids=resolved_local_ids,
                ):
                    updated_count += 1
            if idx % progress_step == 0 or idx == total:
                self._report_progress(idx / total, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Incremental studio sync: {idx}/{total} checked ({updated_count} updated)...",
            )

        if (
            self._cache is not None
            and newest_updated_at
            and parse_iso_timestamp(newest_updated_at) > watermark_dt
        ):
            self._cache.set_metadata(
                endpoint,
                "local_studio_sync_watermark",
                watermark_key,
                newest_updated_at,
                time.time(),
            )
            self.logger.debug(
                f"Advanced local studio sync watermark to {newest_updated_at}."
            )

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Incremental studio sync complete: checked {total} local studio(s) since {watermark} ({updated_count} updated)."
        )
        return updated_count

    def _build_tag_update_payload(
        self,
        local_tag: dict[str, Any],
        missing_tag: dict[str, Any],
        resolved_parent_ids: list[Any],
    ) -> dict[str, Any] | None:
        desired_name = local_tag.get("name") or missing_tag.get("name") or ""
        desired_sort_name = local_tag.get("sort_name") or ""
        desired_aliases = list(local_tag.get("aliases") or [])
        desired_description = local_tag.get("description") or ""
        desired_stash_ids = _merge_stash_ids(
            local_tag.get("stash_ids"), missing_tag.get("stash_ids")
        )

        current_name = missing_tag.get("name") or ""
        current_sort_name = missing_tag.get("sort_name") or ""
        current_aliases = list(missing_tag.get("aliases") or [])
        current_description = missing_tag.get("description") or ""
        current_stash_pairs = {
            (e["endpoint"], e["stash_id"])
            for e in _merge_stash_ids(missing_tag.get("stash_ids"))
        }
        desired_stash_pairs = {(e["endpoint"], e["stash_id"]) for e in desired_stash_ids}
        current_parent_strs = sorted(
            str(parent["id"])
            for parent in (missing_tag.get("parents") or [])
            if isinstance(parent, dict) and parent.get("id") is not None
        )
        desired_parent_strs = sorted(str(pid) for pid in resolved_parent_ids)

        if not any(
            [
                desired_name != current_name,
                desired_sort_name != current_sort_name,
                desired_aliases != current_aliases,
                desired_description != current_description,
                desired_stash_pairs != current_stash_pairs,
                desired_parent_strs != current_parent_strs,
            ]
        ):
            return None

        return {
            "id": missing_tag["id"],
            "name": desired_name,
            "sort_name": desired_sort_name,
            "aliases": desired_aliases,
            "description": desired_description,
            "stash_ids": desired_stash_ids,
            "parent_ids": resolved_parent_ids,
        }

    def _sync_single_local_tag(
        self,
        local_tag: dict[str, Any],
        missing_tag: dict[str, Any],
        local_by_id: dict[str, dict[str, Any]] | None = None,
        missing_by_stash_id: dict[str, dict[str, Any]] | None = None,
        missing_by_name: dict[str, list[dict[str, Any]]] | None = None,
        resolved_local_ids: dict[str, Any] | None = None,
    ) -> bool:
        visiting = {str(local_tag["id"])} if local_tag.get("id") is not None else set()
        resolved_parent_ids: list[Any] = []
        seen_parent_strs: set[str] = set()
        for local_parent in local_tag.get("parents") or []:
            if not isinstance(local_parent, dict) or local_parent.get("id") is None:
                continue
            parent_missing_id = self._ensure_local_tag_in_missing_stash(
                local_parent["id"],
                visiting=visiting,
                local_by_id=local_by_id,
                missing_by_stash_id=missing_by_stash_id,
                missing_by_name=missing_by_name,
                resolved_local_ids=resolved_local_ids,
            )
            if parent_missing_id is not None and str(parent_missing_id) not in seen_parent_strs:
                seen_parent_strs.add(str(parent_missing_id))
                resolved_parent_ids.append(parent_missing_id)

        payload = self._build_tag_update_payload(
            local_tag, missing_tag, resolved_parent_ids
        )
        if payload is None:
            return False

        try:
            self.missing_stash_client.update_tag(payload)
        except Exception as exc:
            self.logger.warning(
                f"Failed to update missing tag '{missing_tag.get('name')}' (ID: {missing_tag.get('id')}): {exc}"
            )
            return False

        missing_tag["name"] = payload["name"]
        missing_tag["sort_name"] = payload["sort_name"]
        missing_tag["aliases"] = payload["aliases"]
        missing_tag["description"] = payload["description"]
        missing_tag["stash_ids"] = payload["stash_ids"]
        missing_tag["parents"] = [{"id": pid} for pid in resolved_parent_ids]
        self.logger.debug(
            f"Updated missing tag '{payload['name']}' (ID: {missing_tag['id']}) from local Stash."
        )
        return True

    def _drain_newly_created_tags(self) -> list[dict[str, Any]]:
        pop_fn = getattr(self.missing_stash_client, "pop_newly_created_tags", None)
        if not callable(pop_fn):
            return []
        raw = pop_fn()
        return [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []

    def _sync_tags_from_local(
        self, progress_range: tuple[float, float] | None = None
    ) -> int:
        endpoint = self.config.get("stashboxEndpoint")
        watermark_key = getattr(self.missing_stash_client, "address", "default")
        if self._cache is not None and endpoint:
            hit, watermark = self._cache.get_metadata(
                endpoint,
                "local_tag_sync_watermark",
                watermark_key,
                ttl_seconds=None,
            )
            if hit and isinstance(watermark, str) and watermark:
                return self._sync_tags_from_local_incremental(
                    endpoint, watermark_key, watermark, progress_range=progress_range
                )

        initial_watermark: str | None = None
        if self._cache is not None and endpoint:
            try:
                latest = self.local_stash_client.find_tags_updated_paginated(1, 1)
                if isinstance(latest, list) and latest and isinstance(latest[0], dict):
                    initial_watermark = latest[0].get("updated_at")
            except Exception as exc:
                self.logger.debug(
                    f"Could not peek initial local tag sync watermark ({exc}); skipping watermark save."
                )

        self._drain_newly_created_tags()
        updated_count = self._sync_tags_from_local_backfill(progress_range=progress_range)
        if self._cache is not None and endpoint and initial_watermark:
            self._cache.set_metadata(
                endpoint,
                "local_tag_sync_watermark",
                watermark_key,
                initial_watermark,
                time.time(),
            )
            self.logger.debug(f"Saved initial local tag sync watermark: {initial_watermark}")
        return updated_count

    def _sync_tags_from_local_backfill(
        self, progress_range: tuple[float, float] | None = None
    ) -> int:
        self.logger.info("Loading missing Stash tags for backfill sync...")
        raw_missing = self.missing_stash_client.find_all_tags_for_sync()
        missing_tags = (
            [t for t in raw_missing if isinstance(t, dict)]
            if isinstance(raw_missing, list)
            else []
        )
        if not missing_tags:
            self._report_progress(1.0, progress_range)
            return 0

        self.logger.info(
            f"Backfilling metadata & hierarchies across {len(missing_tags)} missing Stash tag(s)..."
        )
        local_tags: list[dict[str, Any]] = []
        page = 1
        last_log = self._clock()
        while True:
            batch = self.local_stash_client.find_tags_updated_paginated(
                page, LOCAL_SCENES_PER_PAGE
            )
            if not isinstance(batch, list) or not batch:
                break
            local_tags.extend(t for t in batch if isinstance(t, dict))
            self.logger.debug(
                f"Tag backfill sync: loaded local Stash page {page} ({len(local_tags)} tag(s) so far)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Tag backfill sync: loading local tags — page {page} ({len(local_tags)} loaded)...",
            )
            if len(batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1

        if not local_tags:
            self._report_progress(1.0, progress_range)
            return 0

        local_by_id: dict[str, dict[str, Any]] = {}
        local_by_stash_id: dict[str, dict[str, Any]] = {}
        local_by_name: dict[str, list[dict[str, Any]]] = {}
        for tag in local_tags:
            if tag.get("id") is not None:
                local_by_id[str(tag["id"])] = tag
            sid = self._get_stash_id(tag)
            if sid and sid not in local_by_stash_id:
                local_by_stash_id[sid] = tag
            if isinstance(tag.get("name"), str) and tag["name"]:
                local_by_name.setdefault(tag["name"].casefold(), []).append(tag)

        missing_by_stash_id: dict[str, dict[str, Any]] = {}
        missing_by_name: dict[str, list[dict[str, Any]]] = {}
        resolved_local_ids: dict[str, Any] = {}
        for missing_tag in missing_tags:
            sid = self._get_stash_id(missing_tag)
            if sid and sid not in missing_by_stash_id:
                missing_by_stash_id[sid] = missing_tag
            if isinstance(missing_tag.get("name"), str) and missing_tag["name"]:
                missing_by_name.setdefault(
                    missing_tag["name"].casefold(), []
                ).append(missing_tag)

        updated_count = 0
        total = len(missing_tags)
        progress_step = max(1, total // 25)
        last_log = self._clock()
        for idx, missing_tag in enumerate(missing_tags, start=1):
            missing_sid = self._get_stash_id(missing_tag)
            local_match = local_by_stash_id.get(missing_sid) if missing_sid else None
            if local_match is None and isinstance(missing_tag.get("name"), str):
                for candidate in local_by_name.get(missing_tag["name"].casefold(), []):
                    if not self._missing_item_conflicts_with_local(
                        missing_tag, self._get_stash_id(candidate)
                    ):
                        local_match = candidate
                        break
            if local_match is not None:
                if local_match.get("id") is not None and missing_tag.get("id") is not None:
                    resolved_local_ids.setdefault(
                        str(local_match["id"]), missing_tag["id"]
                    )
                if self._sync_single_local_tag(
                    local_match,
                    missing_tag,
                    local_by_id=local_by_id,
                    missing_by_stash_id=missing_by_stash_id,
                    missing_by_name=missing_by_name,
                    resolved_local_ids=resolved_local_ids,
                ):
                    updated_count += 1
            if idx % progress_step == 0 or idx == total:
                self._report_progress(idx / total, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Tag backfill sync: {idx}/{total} checked ({updated_count} updated)...",
            )

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Tag backfill sync complete: checked {total} tag(s) ({updated_count} updated)."
        )
        return updated_count

    def _sync_tags_from_local_incremental(
        self,
        endpoint: str,
        watermark_key: str,
        watermark: str,
        progress_range: tuple[float, float] | None = None,
    ) -> int:
        watermark_dt = parse_iso_timestamp(watermark)
        self.logger.info(f"Checking local tags updated since {watermark}...")
        changed_tags: list[dict[str, Any]] = []
        newest_updated_at: str | None = None
        page = 1
        reached_watermark = False
        last_log = self._clock()

        while True:
            batch = self.local_stash_client.find_tags_updated_paginated(
                page, LOCAL_SCENES_PER_PAGE
            )
            if not isinstance(batch, list) or not batch:
                break
            if page == 1 and isinstance(batch[0], dict):
                newest_updated_at = batch[0].get("updated_at")

            for tag in batch:
                if not isinstance(tag, dict):
                    continue
                tag_updated = tag.get("updated_at")
                if tag_updated and parse_iso_timestamp(tag_updated) < watermark_dt:
                    reached_watermark = True
                    break
                changed_tags.append(tag)

            self.logger.debug(
                f"Incremental tag sync: scanned local Stash page {page} ({len(changed_tags)} updated tag(s) so far)."
            )
            last_log = self._maybe_log_progress(
                last_log,
                f"Incremental tag sync: scanning local tags — page {page} ({len(changed_tags)} updated)...",
            )
            if reached_watermark or len(batch) < LOCAL_SCENES_PER_PAGE:
                break
            page += 1

        candidates_by_id: dict[str, dict[str, Any]] = {}
        candidate_list: list[dict[str, Any]] = []

        def _add_candidate(tag_obj: dict[str, Any]) -> None:
            tid_key = str(tag_obj["id"]) if tag_obj.get("id") is not None else None
            if tid_key is not None:
                if tid_key not in candidates_by_id:
                    candidates_by_id[tid_key] = tag_obj
                    candidate_list.append(tag_obj)
            else:
                candidate_list.append(tag_obj)

        for tag in changed_tags:
            _add_candidate(tag)
            if tag.get("children") and tag.get("id") is not None:
                children = self.local_stash_client.find_child_tags(
                    tag["id"], fragment=LOCAL_TAG_SYNC_FRAGMENT
                )
                if isinstance(children, list):
                    for child in children:
                        if isinstance(child, dict):
                            _add_candidate(child)

        for created_tag in self._drain_newly_created_tags():
            local_match: dict[str, Any] | None = None
            sid = self._get_stash_id(created_tag)
            if sid and endpoint:
                fetched = self.local_stash_client.find_tag_by_stash_id(endpoint, sid)
                if isinstance(fetched, dict):
                    local_match = fetched
            if local_match is None and isinstance(created_tag.get("name"), str) and created_tag["name"]:
                fetched_by_name = self.local_stash_client.find_tag_for_sync(
                    created_tag["name"]
                )
                if isinstance(fetched_by_name, dict) and not self._missing_item_conflicts_with_local(
                    created_tag, self._get_stash_id(fetched_by_name)
                ):
                    local_match = fetched_by_name
            if local_match is not None:
                _add_candidate(local_match)

        total = len(candidate_list)
        if not total:
            self.logger.info(
                f"Incremental tag sync complete: no local tags updated since {watermark} (0 updated)."
            )
            self._report_progress(1.0, progress_range)
            return 0

        updated_count = 0
        resolved_local_ids: dict[str, Any] = {}
        progress_step = max(1, total // 25)
        last_log = self._clock()
        for idx, local_tag in enumerate(candidate_list, start=1):
            missing_tag = self._find_missing_tag_match(local_tag)
            if missing_tag is not None:
                if local_tag.get("id") is not None and missing_tag.get("id") is not None:
                    resolved_local_ids.setdefault(
                        str(local_tag["id"]), missing_tag["id"]
                    )
                if self._sync_single_local_tag(
                    local_tag,
                    missing_tag,
                    local_by_id=candidates_by_id,
                    resolved_local_ids=resolved_local_ids,
                ):
                    updated_count += 1
            if idx % progress_step == 0 or idx == total:
                self._report_progress(idx / total, progress_range)
            last_log = self._maybe_log_progress(
                last_log,
                f"Incremental tag sync: {idx}/{total} checked ({updated_count} updated)...",
            )

        if (
            self._cache is not None
            and newest_updated_at
            and parse_iso_timestamp(newest_updated_at) > watermark_dt
        ):
            self._cache.set_metadata(
                endpoint,
                "local_tag_sync_watermark",
                watermark_key,
                newest_updated_at,
                time.time(),
            )
            self.logger.debug(
                f"Advanced local tag sync watermark to {newest_updated_at}."
            )

        self._report_progress(1.0, progress_range)
        self.logger.info(
            f"Incremental tag sync complete: checked {total} local tag(s) since {watermark} ({updated_count} updated)."
        )
        return updated_count

    def find_selected_local_studios(self):
        tag_ids = self._resolve_tag_ids()
        if not tag_ids:
            self.logger.warning("No valid tags found for studio selection.")
            return []
        return self.local_stash_client.find_studios_by_tags(tag_ids)

    def process_studios(
        self,
        run_cleanup: bool = True,
        prune_orphans: bool = True,
        cleared_orphan_candidates: set[str] | None = None,
        existing_missing_scenes: list[dict[str, Any]] | None = None,
        known_missing_performers_by_stash_id: dict[str, int] | None = None,
        progress_range: tuple[float, float] | None = (0.0, 1.0),
        run_fingerprint_tagging: bool = True,
        fingerprint_scenes_collector: list[dict] | None = None,
    ):
        self._report_progress(0.0, progress_range)
        selected_studios = self.find_selected_local_studios()
        if not selected_studios:
            self.logger.info("No studios found with configured tags.")
            self._sync_existing_scene_provenance(
                "studio",
                {},
                existing_missing_scenes=existing_missing_scenes,
                prune_orphans=prune_orphans,
                cleared_orphan_candidates=cleared_orphan_candidates,
                progress_range=self._subrange(progress_range, 0.85, 0.91),
            )
            self._sync_studios_from_local(
                progress_range=self._subrange(progress_range, 0.91, 0.96)
            )
            if run_cleanup:
                self._cleanup_duplicate_missing_scenes()
            self._report_progress(1.0, progress_range)
            return

        endpoint = self.config.get("stashboxEndpoint")
        all_studio_stash_ids = []
        seen_studio_ids: set[str] = set()
        studio_entries_by_id: dict[str, list[tuple[str, list[str]]]] = {}
        self.logger.info(
            f"Resolving studio hierarchies for {len(selected_studios)} selected studio(s)..."
        )
        for root_studio in selected_studios:
            triggers = self._matching_configured_tags(root_studio)
            root_studio_stash_id = self._get_stash_id(root_studio)
            root_found_stash_id = False
            visited_local_ids: set[str] = set()
            queue: deque[tuple[dict[str, Any], str | None]] = deque([(root_studio, None)])

            while queue:
                studio, via_name = queue.popleft()
                local_id = studio.get("id")
                if local_id is not None:
                    local_id_str = str(local_id)
                    if local_id_str in visited_local_ids:
                        continue
                    visited_local_ids.add(local_id_str)

                studio_stash_id = self._get_stash_id(studio)
                if studio_stash_id:
                    root_found_stash_id = True
                    entry_name = (
                        studio["name"]
                        if via_name is None
                        else f"{studio['name']} (via {via_name})"
                    )
                    studio_entries_by_id.setdefault(studio_stash_id, []).append(
                        (entry_name, triggers)
                    )
                    if studio_stash_id not in seen_studio_ids:
                        seen_studio_ids.add(studio_stash_id)
                        all_studio_stash_ids.append(studio_stash_id)
                        parent_label = via_name or studio["name"]
                        self.logger.info(f"Studio {studio['name']}: Collecting sub-studios...")
                        children = self.stashbox_client.find_studio_children(studio_stash_id)
                        for child in children:
                            child_id = child["id"]
                            if child_id not in seen_studio_ids:
                                seen_studio_ids.add(child_id)
                                all_studio_stash_ids.append(child_id)
                            studio_entries_by_id.setdefault(child_id, []).append(
                                (f"{child['name']} (via {parent_label})", triggers)
                            )
                            self.logger.debug(f"  Sub-studio: {child['name']} ({child_id})")

                if studio.get("child_studios") and local_id is not None:
                    local_children = self.local_stash_client.find_child_studios(local_id)
                    if isinstance(local_children, list):
                        next_via = via_name or root_studio["name"]
                        for local_child in local_children:
                            if not isinstance(local_child, dict):
                                continue
                            child_local_id = local_child.get("id")
                            if child_local_id is None or str(child_local_id) not in visited_local_ids:
                                queue.append((local_child, next_via))

            if not root_studio_stash_id and not root_found_stash_id:
                self.logger.warning(
                    f"Studio {root_studio['name']} does not have a Stashbox ID for endpoint {endpoint}. Skipping..."
                )
            elif not root_studio_stash_id and root_found_stash_id:
                self.logger.info(
                    f"Studio {root_studio['name']} has no Stashbox ID; collected local sub-studio(s) with Stashbox IDs."
                )

        if not all_studio_stash_ids:
            self.logger.info("No studios with valid Stashbox IDs found.")
            self._sync_existing_scene_provenance(
                "studio",
                {},
                existing_missing_scenes=existing_missing_scenes,
                prune_orphans=prune_orphans,
                cleared_orphan_candidates=cleared_orphan_candidates,
                progress_range=self._subrange(progress_range, 0.85, 0.91),
            )
            self._sync_studios_from_local(
                progress_range=self._subrange(progress_range, 0.91, 0.96)
            )
            if run_cleanup:
                self._cleanup_duplicate_missing_scenes()
            self._report_progress(1.0, progress_range)
            return

        self._report_progress(0.05, progress_range)
        self.logger.info(f"Querying scenes for {len(all_studio_stash_ids)} studio(s)...")
        stashbox_scenes = self.stashbox_client.query_scenes_by_studio(all_studio_stash_ids)
        stashbox_scenes = self._deduplicate_scenes(stashbox_scenes)
        self.logger.info(f"Found {len(stashbox_scenes)} unique scenes from stashbox.")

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
        if existing_missing_scenes is None:
            existing_missing_scenes = self._load_existing_missing_scenes()
        missing_scenes = self._find_missing_scenes(
            filtered_scenes, existing_missing_scenes
        )
        self.logger.info(f"Found {len(missing_scenes)} new missing scenes to create.")
        self._report_progress(0.15, progress_range)

        missing_performers_by_stash_id = self._ensure_performers_for_scenes(
            missing_scenes,
            known_missing_performers_by_stash_id=known_missing_performers_by_stash_id,
            progress_range=self._subrange(progress_range, 0.15, 0.25),
        )
        if known_missing_performers_by_stash_id is not None:
            known_missing_performers_by_stash_id.update(
                {
                    k: v
                    for k, v in missing_performers_by_stash_id.items()
                    if v is not None
                }
            )
        created_ids = self._create_missing_scenes(
            missing_scenes,
            missing_performers_by_stash_id,
            provenance_source="studio",
            provenance_by_scene_id=provenance_by_scene_id,
            skip_existence_check=True,
            existing_missing_scenes=existing_missing_scenes,
            progress_range=self._subrange(progress_range, 0.25, 0.85),
        )
        self._sync_existing_scene_provenance(
            "studio",
            provenance_by_scene_id,
            existing_missing_scenes=existing_missing_scenes,
            prune_orphans=prune_orphans,
            cleared_orphan_candidates=cleared_orphan_candidates,
            progress_range=self._subrange(progress_range, 0.85, 0.91),
        )
        self._sync_studios_from_local(
            progress_range=self._subrange(progress_range, 0.91, 0.96)
        )
        if self._is_fingerprint_tagging_enabled():
            target_scenes = self._collect_unmatched_stashbox_scenes(
                filtered_scenes, missing_scenes, existing_missing_scenes
            )
            if fingerprint_scenes_collector is not None:
                fingerprint_scenes_collector.extend(target_scenes)
            elif run_fingerprint_tagging:
                self._tag_unmatched_local_scenes_by_fingerprint(target_scenes)
        if run_cleanup:
            self._cleanup_duplicate_missing_scenes()
        self._report_progress(1.0, progress_range)
        self._log_process_summary("Studios", len(created_ids))

    def process_tags(
        self,
        run_cleanup: bool = True,
        prune_orphans: bool = True,
        cleared_orphan_candidates: set[str] | None = None,
        existing_missing_scenes: list[dict[str, Any]] | None = None,
        known_missing_performers_by_stash_id: dict[str, int] | None = None,
        progress_range: tuple[float, float] | None = (0.0, 1.0),
        run_fingerprint_tagging: bool = True,
        fingerprint_scenes_collector: list[dict] | None = None,
    ):
        self._report_progress(0.0, progress_range)
        resolved_parent_tags = self._resolve_tags()
        if not resolved_parent_tags:
            self.logger.warning("No valid tags found for tag selection.")
            self._sync_existing_scene_provenance(
                "tag",
                {},
                existing_missing_scenes=existing_missing_scenes,
                prune_orphans=prune_orphans,
                cleared_orphan_candidates=cleared_orphan_candidates,
                progress_range=self._subrange(progress_range, 0.85, 0.91),
            )
            self._sync_tags_from_local(
                progress_range=self._subrange(progress_range, 0.91, 0.96)
            )
            if run_cleanup:
                self._cleanup_duplicate_missing_scenes()
            self._report_progress(1.0, progress_range)
            return

        resolved_tags: list[tuple[str, str]] = []
        seen_tag_ids: set[str] = set()
        tag_entries_by_stash_id: dict[str, list[tuple[str, list[str]]]] = {}
        self.logger.info(
            f"Resolving tag hierarchies under {len(resolved_parent_tags)} selection tag(s)..."
        )
        last_log = self._clock()
        for parent_tag_id, parent_tag_name in resolved_parent_tags:
            direct_children = self.local_stash_client.find_child_tags(parent_tag_id)
            if not direct_children:
                self.logger.info(f"No child tags found for tag ID {parent_tag_id}.")
                continue

            visited_local_ids: set[str] = {str(parent_tag_id)}
            queue: deque[tuple[dict[str, Any], str | None, bool]] = deque(
                (child, None, True)
                for child in direct_children
                if isinstance(child, dict)
            )
            while queue:
                tag, via_name, is_direct_child = queue.popleft()
                tag_id = tag.get("id")
                if tag_id is not None:
                    tag_id_str = str(tag_id)
                    if tag_id_str in visited_local_ids:
                        continue
                    visited_local_ids.add(tag_id_str)

                tag_name = tag["name"]
                has_local_children = bool(tag.get("children")) or (tag.get("child_count") or 0) > 0
                stashbox_tag_id = self._get_stash_id(tag)
                entry_name = (
                    tag_name if via_name is None else f"{tag_name} (via {via_name})"
                )
                if stashbox_tag_id:
                    self.logger.debug(
                        f"Tag '{tag_name}': Using local stash_id {stashbox_tag_id}."
                    )
                else:
                    self.logger.debug(
                        f"Tag '{tag_name}': Looking up in stashbox tag catalog..."
                    )
                    stashbox_tag_id = self.stashbox_client.find_tag_id(tag_name)
                    if not stashbox_tag_id:
                        if has_local_children:
                            self.logger.debug(
                                f"Tag '{tag_name}' not found on stashbox; descending into child tag(s)..."
                            )
                        elif is_direct_child:
                            self.logger.warning(f"Tag '{tag_name}' not found on stashbox. Skipping...")
                        else:
                            self.logger.debug(f"Tag '{tag_name}' not found on stashbox. Skipping...")

                if stashbox_tag_id:
                    tag_entries_by_stash_id.setdefault(stashbox_tag_id, []).append(
                        (entry_name, [parent_tag_name])
                    )
                    if stashbox_tag_id not in seen_tag_ids:
                        seen_tag_ids.add(stashbox_tag_id)
                        resolved_tags.append((stashbox_tag_id, tag_name))

                if has_local_children and tag_id is not None:
                    next_children = self.local_stash_client.find_child_tags(tag_id)
                    if isinstance(next_children, list):
                        next_via = via_name or tag_name
                        for sub in next_children:
                            if isinstance(sub, dict):
                                queue.append((sub, next_via, False))

                last_log = self._maybe_log_progress(
                    last_log,
                    f"Resolving tag hierarchies: {len(resolved_tags)} stashbox tag(s) resolved so far...",
                )

        if not resolved_tags:
            self.logger.info("No tags with valid Stashbox IDs found.")
            self._sync_existing_scene_provenance(
                "tag",
                {},
                existing_missing_scenes=existing_missing_scenes,
                prune_orphans=prune_orphans,
                cleared_orphan_candidates=cleared_orphan_candidates,
                progress_range=self._subrange(progress_range, 0.85, 0.91),
            )
            self._sync_tags_from_local(
                progress_range=self._subrange(progress_range, 0.91, 0.96)
            )
            if run_cleanup:
                self._cleanup_duplicate_missing_scenes()
            self._report_progress(1.0, progress_range)
            return

        self._report_progress(0.05, progress_range)
        self.logger.info(f"Querying scenes for {len(resolved_tags)} tag(s)...")
        all_stashbox_scenes = self.stashbox_client.query_scenes_by_tags(resolved_tags)
        all_stashbox_scenes = self._deduplicate_scenes(all_stashbox_scenes)
        self.logger.info(f"Found {len(all_stashbox_scenes)} unique scenes from stashbox.")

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
        if existing_missing_scenes is None:
            existing_missing_scenes = self._load_existing_missing_scenes()
        missing_scenes = self._find_missing_scenes(
            filtered_scenes, existing_missing_scenes
        )
        self.logger.info(f"Found {len(missing_scenes)} new missing scenes to create.")
        self._report_progress(0.15, progress_range)

        missing_performers_by_stash_id = self._ensure_performers_for_scenes(
            missing_scenes,
            known_missing_performers_by_stash_id=known_missing_performers_by_stash_id,
            progress_range=self._subrange(progress_range, 0.15, 0.25),
        )
        if known_missing_performers_by_stash_id is not None:
            known_missing_performers_by_stash_id.update(
                {
                    k: v
                    for k, v in missing_performers_by_stash_id.items()
                    if v is not None
                }
            )
        created_ids = self._create_missing_scenes(
            missing_scenes,
            missing_performers_by_stash_id,
            provenance_source="tag",
            provenance_by_scene_id=provenance_by_scene_id,
            skip_existence_check=True,
            existing_missing_scenes=existing_missing_scenes,
            progress_range=self._subrange(progress_range, 0.25, 0.85),
        )
        self._sync_existing_scene_provenance(
            "tag",
            provenance_by_scene_id,
            existing_missing_scenes=existing_missing_scenes,
            prune_orphans=prune_orphans,
            cleared_orphan_candidates=cleared_orphan_candidates,
            progress_range=self._subrange(progress_range, 0.85, 0.91),
        )
        self._sync_tags_from_local(
            progress_range=self._subrange(progress_range, 0.91, 0.96)
        )
        if self._is_fingerprint_tagging_enabled():
            target_scenes = self._collect_unmatched_stashbox_scenes(
                filtered_scenes, missing_scenes, existing_missing_scenes
            )
            if fingerprint_scenes_collector is not None:
                fingerprint_scenes_collector.extend(target_scenes)
            elif run_fingerprint_tagging:
                self._tag_unmatched_local_scenes_by_fingerprint(target_scenes)
        if run_cleanup:
            self._cleanup_duplicate_missing_scenes()
        self._report_progress(1.0, progress_range)
        self._log_process_summary("Tags", len(created_ids))

    def process_all(self) -> None:
        """Run Performers, Studios, and Tags modes together, then prune orphans and clean duplicates once."""
        self.logger.info("Running Update All (Performers, Studios, Tags)...")
        self._report_progress(0.0)
        existing_missing_scenes = self._load_existing_missing_scenes()
        self._report_progress(0.03)
        cleared_orphan_candidates: set[str] = set()
        known_missing_performers_by_stash_id: dict[str, int] = {}
        fingerprint_scenes_collector: list[dict] = []
        self.process_performers(
            run_cleanup=False,
            prune_orphans=False,
            cleared_orphan_candidates=cleared_orphan_candidates,
            existing_missing_scenes=existing_missing_scenes,
            known_missing_performers_by_stash_id=known_missing_performers_by_stash_id,
            progress_range=(0.03, 0.55),
            run_fingerprint_tagging=False,
            fingerprint_scenes_collector=fingerprint_scenes_collector,
        )
        self.process_studios(
            run_cleanup=False,
            prune_orphans=False,
            cleared_orphan_candidates=cleared_orphan_candidates,
            existing_missing_scenes=existing_missing_scenes,
            known_missing_performers_by_stash_id=known_missing_performers_by_stash_id,
            progress_range=(0.55, 0.80),
            run_fingerprint_tagging=False,
            fingerprint_scenes_collector=fingerprint_scenes_collector,
        )
        self.process_tags(
            run_cleanup=False,
            prune_orphans=False,
            cleared_orphan_candidates=cleared_orphan_candidates,
            existing_missing_scenes=existing_missing_scenes,
            known_missing_performers_by_stash_id=known_missing_performers_by_stash_id,
            progress_range=(0.80, 0.95),
            run_fingerprint_tagging=False,
            fingerprint_scenes_collector=fingerprint_scenes_collector,
        )
        self._prune_orphaned_provenance_scenes(
            cleared_orphan_candidates,
            existing_missing_scenes=existing_missing_scenes,
            progress_range=(0.95, 0.98),
        )
        if self._is_fingerprint_tagging_enabled() and fingerprint_scenes_collector:
            self._tag_unmatched_local_scenes_by_fingerprint(fingerprint_scenes_collector)
        self._cleanup_duplicate_missing_scenes()
        self._report_progress(1.0)
        self.logger.info("Update All complete.")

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
