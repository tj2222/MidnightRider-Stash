"""Scene provenance formatting, header rendering, and diff helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

SOURCE_ORDER = ("performer", "studio", "tag")
SOURCE_KEY = {
    "performer": "cts_performer",
    "studio": "cts_studio",
    "tag": "cts_tag",
}
SOURCE_LABEL = {
    "performer": "Performer",
    "studio": "Studio",
    "tag": "Tag",
}
HEADER_END = "--[CompleteTheStash]--"
LEGACY_HEADER_START = "[CompleteTheStash]"
LEGACY_HEADER_END = "---"
_SOURCE_LINE_PREFIXES = tuple(f"{SOURCE_LABEL[src]}: " for src in SOURCE_ORDER)


def format_provenance_value(entries: list[tuple[str, Iterable[str]]]) -> str:
    """Format sorted unique `Name [tag1, tag2]` provenance entries for one source type."""
    triggers_by_name: dict[str, set[str]] = {}
    for name, triggers in entries:
        clean_name = name.strip()
        if not clean_name:
            continue
        bucket = triggers_by_name.setdefault(clean_name, set())
        for trig in triggers:
            clean_trig = trig.strip()
            if clean_trig:
                bucket.add(clean_trig)

    formatted: list[str] = []
    for name in sorted(triggers_by_name, key=str.casefold):
        sorted_triggers = sorted(triggers_by_name[name], key=str.casefold)
        if sorted_triggers:
            formatted.append(f"{name} [{', '.join(sorted_triggers)}]")
        else:
            formatted.append(name)
    return ", ".join(formatted)


def strip_provenance_header(details: str | None) -> str:
    """Strip an existing provenance header block (current or legacy format) if present."""
    if not details:
        return ""

    text_len = len(details)
    if details.startswith(f"{LEGACY_HEADER_START}\r\n"):
        pos = len(LEGACY_HEADER_START) + 2
        is_legacy = True
    elif details.startswith(f"{LEGACY_HEADER_START}\n"):
        pos = len(LEGACY_HEADER_START) + 1
        is_legacy = True
    else:
        pos = 0
        is_legacy = False

    saw_source_line = False
    while pos <= text_len:
        newline_idx = details.find("\n", pos)
        if newline_idx == -1:
            line = details[pos:].rstrip("\r")
            end_pos = text_len
        else:
            line = details[pos:newline_idx].rstrip("\r")
            end_pos = newline_idx + 1

        if is_legacy:
            if line == LEGACY_HEADER_END:
                return details[end_pos:]
        else:
            if line == HEADER_END:
                return details[end_pos:] if saw_source_line else details
            if line.startswith(_SOURCE_LINE_PREFIXES):
                saw_source_line = True
            else:
                return details

        if newline_idx == -1:
            break
        pos = end_pos

    return details


def render_provenance_header(source_values: dict[str, str]) -> str:
    """Render the multi-line provenance header ending with `--[CompleteTheStash]--`."""
    lines: list[str] = []
    for src in SOURCE_ORDER:
        val = (source_values.get(src) or "").strip()
        if val:
            lines.append(f"{SOURCE_LABEL[src]}: {val}")
    if not lines:
        return ""
    return "\n".join(lines) + f"\n{HEADER_END}"


def apply_provenance_to_details(details: str | None, source_values: dict[str, str]) -> str:
    """Prepend (or replace/remove) the provenance header on a scene description."""
    body = strip_provenance_header(details)
    header = render_provenance_header(source_values)
    if not header:
        return body
    return f"{header}\n{body}" if body else header


def compute_scene_provenance_update(
    existing_scene: dict[str, Any],
    source_type: str,
    desired_value: str | None,
    get_tag_id: Callable[[str], int],
) -> dict[str, Any] | None:
    """Compute minimal `SceneUpdateInput` for one source type, or `None` if already in sync."""
    key = SOURCE_KEY[source_type]
    desired = (desired_value or "").strip() or None
    current_custom_fields = existing_scene.get("custom_fields") or {}

    merged_sources: dict[str, str] = {}
    for src in SOURCE_ORDER:
        if src == source_type:
            if desired:
                merged_sources[src] = desired
        else:
            existing_val = current_custom_fields.get(SOURCE_KEY[src])
            if isinstance(existing_val, str) and existing_val.strip():
                merged_sources[src] = existing_val.strip()

    custom_fields_payload: dict[str, Any] | None = None
    if desired:
        if current_custom_fields.get(key) != desired:
            custom_fields_payload = {"partial": {key: desired}}
    elif key in current_custom_fields:
        custom_fields_payload = {"remove": [key]}

    current_details = existing_scene.get("details") or ""
    desired_details = apply_provenance_to_details(current_details, merged_sources)
    details_changed = desired_details != current_details

    existing_tags = existing_scene.get("tags") or []
    has_cts_tag = any(
        (tag.get("name") or "").lower() == key.lower() for tag in existing_tags
    )
    new_tag_ids: list[Any] | None = None
    if desired and not has_cts_tag:
        cts_tag_id = get_tag_id(key)
        seen_ids: set[Any] = set()
        new_tag_ids = []
        for tag in existing_tags:
            tid = tag["id"]
            if tid not in seen_ids:
                seen_ids.add(tid)
                new_tag_ids.append(tid)
        if cts_tag_id not in seen_ids:
            new_tag_ids.append(cts_tag_id)
    elif not desired and has_cts_tag:
        new_tag_ids = [
            tag["id"]
            for tag in existing_tags
            if (tag.get("name") or "").lower() != key.lower()
        ]

    if custom_fields_payload is None and not details_changed and new_tag_ids is None:
        return None

    update_input: dict[str, Any] = {"id": existing_scene["id"]}
    if custom_fields_payload is not None:
        update_input["custom_fields"] = custom_fields_payload
    if details_changed:
        update_input["details"] = desired_details
    if new_tag_ids is not None:
        update_input["tag_ids"] = new_tag_ids
    return update_input


def has_source_provenance(scene: dict[str, Any], source_type: str) -> bool:
    """Return True if `scene` carries provenance for `source_type`."""
    key = SOURCE_KEY[source_type]
    custom_fields = scene.get("custom_fields") or {}
    val = custom_fields.get(key)
    if isinstance(val, str) and val.strip():
        return True
    key_lower = key.lower()
    return any(
        isinstance(tag, dict) and (tag.get("name") or "").lower() == key_lower
        for tag in (scene.get("tags") or [])
    )


def has_any_provenance(scene: dict[str, Any]) -> bool:
    """Return True if `scene` carries provenance from any configured source."""
    return any(has_source_provenance(scene, src) for src in SOURCE_ORDER)


def has_other_source_provenance(scene: dict[str, Any], excluded_source: str) -> bool:
    """Return True if `scene` carries provenance from any source other than `excluded_source`."""
    return any(
        has_source_provenance(scene, src)
        for src in SOURCE_ORDER
        if src != excluded_source
    )
