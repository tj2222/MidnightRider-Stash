from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable

from constants import PHASH_MAX_HAMMING_DISTANCE

SUPPORTED_ALGORITHMS = frozenset({"OSHASH", "MD5", "PHASH"})


def parse_phash(value: str | None) -> int | None:
    """Parse a 64-bit hex phash string into an unsigned integer."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if cleaned.startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned or len(cleaned) > 16:
        return None
    try:
        parsed = int(cleaned, 16)
    except ValueError:
        return None
    if parsed < 0 or parsed >= (1 << 64):
        return None
    return parsed


def normalize_exact_hash(value: str | None) -> str | None:
    """Normalize an exact hash string (oshash/md5) to stripped lowercase hex."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned or None


def _parse_duration(value: int | float | None) -> int | None:
    """Parse a positive duration in seconds into a rounded integer."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    rounded = int(round(num))
    return rounded if rounded > 0 else None


def _normalize_fingerprint(
    algorithm: str | None,
    hash_value: str | None,
    duration: int | float | None,
) -> tuple[str, str, int | None] | None:
    if not isinstance(algorithm, str):
        return None
    alg = algorithm.strip().upper()
    if alg not in SUPPORTED_ALGORITHMS:
        return None
    if alg == "PHASH":
        parsed = parse_phash(hash_value)
        if parsed is None:
            return None
        norm_hash = f"{parsed:016x}"
    else:
        norm_hash = normalize_exact_hash(hash_value)
        if norm_hash is None:
            return None
    return (alg, norm_hash, _parse_duration(duration))


def _dedupe_fingerprints(
    fps: list[tuple[str, str, int | None]],
) -> list[tuple[str, str, int | None]]:
    deduped: dict[tuple[str, str], int | None] = {}
    for alg, norm_hash, dur in fps:
        key = (alg, norm_hash)
        if key not in deduped or (deduped[key] is None and dur is not None):
            deduped[key] = dur
    return [(alg, norm_hash, dur) for (alg, norm_hash), dur in deduped.items()]


def extract_stashbox_fingerprints(scene: dict) -> list[tuple[str, str, int | None]]:
    """Extract normalized (algorithm, hash, duration) tuples from a stashbox scene."""
    fps: list[tuple[str, str, int | None]] = []
    for fp in scene.get("fingerprints") or []:
        if not isinstance(fp, dict):
            continue
        item = _normalize_fingerprint(fp.get("algorithm"), fp.get("hash"), fp.get("duration"))
        if item is not None:
            fps.append(item)
    return _dedupe_fingerprints(fps)


def extract_local_scene_fingerprints(scene: dict) -> list[tuple[str, str, int | None]]:
    """Extract normalized (algorithm, hash, duration) tuples from a local Stash scene."""
    fps: list[tuple[str, str, int | None]] = []
    for file_obj in scene.get("files") or []:
        if not isinstance(file_obj, dict):
            continue
        file_dur = file_obj.get("duration")
        for fp in file_obj.get("fingerprints") or []:
            if not isinstance(fp, dict):
                continue
            item = _normalize_fingerprint(fp.get("type"), fp.get("value"), file_dur)
            if item is not None:
                fps.append(item)
    return _dedupe_fingerprints(fps)


def _durations_compatible(local_dur: int | None, remote_dur: int | None) -> bool:
    """Return True if fuzzy phash durations are compatible or either duration is unknown."""
    if local_dur is None or remote_dur is None or local_dur <= 0 or remote_dur <= 0:
        return True
    tolerance = max(30, int(0.1 * remote_dur))
    return abs(local_dur - remote_dur) <= tolerance


def _build_slice_specs(max_distance: int) -> tuple[tuple[int, int], ...]:
    """Partition 64 bits into (max_distance + 1) disjoint slices via Pigeonhole Principle."""
    num_slices = max_distance + 1
    base_width, remainder = divmod(64, num_slices)
    specs: list[tuple[int, int]] = []
    shift = 0
    for idx in range(num_slices):
        width = base_width + (1 if idx < remainder else 0)
        specs.append((shift, (1 << width) - 1))
        shift += width
    return tuple(specs)


class FingerprintIndex:
    """In-memory index over stashbox scene fingerprints with MIH phash lookup."""

    def __init__(self, max_phash_distance: int = PHASH_MAX_HAMMING_DISTANCE) -> None:
        if max_phash_distance < 0 or max_phash_distance >= 64:
            raise ValueError(f"max_phash_distance must be in [0, 63], got {max_phash_distance}")
        self.max_phash_distance = max_phash_distance
        self._slice_specs = _build_slice_specs(max_phash_distance)
        self._exact: dict[tuple[str, str], list[str]] = defaultdict(list)
        self._phash_slices: list[dict[int, list[tuple[int, str, int | None]]]] = [
            defaultdict(list) for _ in self._slice_specs
        ]
        self._indexed_scene_ids: set[str] = set()

    @property
    def scene_count(self) -> int:
        return len(self._indexed_scene_ids)

    @property
    def is_empty(self) -> bool:
        return not self._exact and not any(self._phash_slices)

    def add_stashbox_scene(
        self,
        scene_id: str,
        fingerprints: Iterable[tuple[str, str, int | None]],
    ) -> None:
        """Index normalized fingerprints for one missing stashbox scene."""
        added = False
        for alg, norm_hash, dur in fingerprints:
            if alg in ("OSHASH", "MD5"):
                self._exact[(alg, norm_hash)].append(scene_id)
                added = True
            elif alg == "PHASH":
                phash_int = parse_phash(norm_hash)
                if phash_int is None:
                    continue
                entry = (phash_int, scene_id, dur)
                for idx, (shift, mask) in enumerate(self._slice_specs):
                    bucket_key = (phash_int >> shift) & mask
                    self._phash_slices[idx][bucket_key].append(entry)
                added = True
        if added:
            self._indexed_scene_ids.add(scene_id)

    @classmethod
    def from_stashbox_scenes(
        cls,
        scenes: Iterable[dict],
        max_phash_distance: int = PHASH_MAX_HAMMING_DISTANCE,
    ) -> FingerprintIndex:
        index = cls(max_phash_distance=max_phash_distance)
        for scene in scenes:
            scene_id = scene.get("id")
            if not scene_id:
                continue
            fps = extract_stashbox_fingerprints(scene)
            if fps:
                index.add_stashbox_scene(scene_id, fps)
        return index

    def find_best_match(
        self,
        local_fingerprints: Iterable[tuple[str, str, int | None]],
    ) -> tuple[str, str, int] | None:
        """Return (stashbox_scene_id, algorithm, hamming_distance) for the best match, or None."""
        local_phashes: list[tuple[int, int | None]] = []

        for alg, norm_hash, dur in local_fingerprints:
            if alg in ("OSHASH", "MD5"):
                matches = self._exact.get((alg, norm_hash))
                if matches:
                    return (matches[0], alg, 0)
            elif alg == "PHASH":
                phash_int = parse_phash(norm_hash)
                if phash_int is not None:
                    local_phashes.append((phash_int, dur))

        if not local_phashes:
            return None

        best_fuzzy: tuple[str, str, int] | None = None
        for local_phash, local_dur in local_phashes:
            seen_candidates: set[tuple[int, str, int | None]] = set()
            for idx, (shift, mask) in enumerate(self._slice_specs):
                bucket_key = (local_phash >> shift) & mask
                candidates = self._phash_slices[idx].get(bucket_key)
                if not candidates:
                    continue
                for candidate in candidates:
                    if candidate in seen_candidates:
                        continue
                    seen_candidates.add(candidate)
                    cand_phash, cand_scene_id, cand_dur = candidate
                    dist = (local_phash ^ cand_phash).bit_count()
                    if dist == 0:
                        return (cand_scene_id, "PHASH", 0)
                    if dist <= self.max_phash_distance and _durations_compatible(local_dur, cand_dur):
                        if best_fuzzy is None or dist < best_fuzzy[2]:
                            best_fuzzy = (cand_scene_id, "PHASH", dist)
        return best_fuzzy
