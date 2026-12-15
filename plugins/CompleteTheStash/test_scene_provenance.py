"""Unit tests for scene provenance formatting, merging, clearing, and workflow integration."""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def _ensure_stashapi_stub() -> None:
    """Provide minimal stashapi stubs when running outside a Stash Python environment."""
    try:
        import stashapi.log  # noqa: F401
        import stashapi.stashapp  # noqa: F401
        return
    except ImportError:
        pass

    stashapi_mod = types.ModuleType("stashapi")
    log_mod = types.ModuleType("stashapi.log")
    for level in ("trace", "debug", "info", "warning", "error", "progress"):
        setattr(log_mod, level, MagicMock())

    stashapp_mod = types.ModuleType("stashapi.stashapp")

    class _DummyStashInterface:
        def __init__(self, *args, **kwargs):
            pass

    stashapp_mod.StashInterface = _DummyStashInterface
    stashapi_mod.log = log_mod
    stashapi_mod.stashapp = stashapp_mod

    sys.modules.setdefault("stashapi", stashapi_mod)
    sys.modules.setdefault("stashapi.log", log_mod)
    sys.modules.setdefault("stashapi.stashapp", stashapp_mod)


_ensure_stashapi_stub()

import CompleteTheStash  # noqa: E402
from SceneProvenance import (  # noqa: E402
    apply_provenance_to_details,
    compute_scene_provenance_update,
    format_provenance_value,
    has_any_provenance,
    has_source_provenance,
    strip_provenance_header,
)
from StashCompleter import StashCompleter  # noqa: E402
from StashboxClient import StashboxClient  # noqa: E402


def _make_stashbox_scene(
    scene_id: str,
    title: str = "Test Scene",
    details: str | None = "Original StashDB description.",
    studio_id: str = "st-1",
    studio_name: str = "Studio One",
    performers: list[dict] | None = None,
    tags: list[dict] | None = None,
) -> dict:
    return {
        "id": scene_id,
        "title": title,
        "details": details,
        "release_date": "2024-06-01",
        "urls": [{"url": f"https://example.com/{scene_id}", "site": {"name": "Studio", "url": ""}}],
        "studio": {"id": studio_id, "name": studio_name, "parent": None},
        "images": [{"id": f"img-{scene_id}", "url": f"https://img/{scene_id}.jpg"}],
        "performers": performers or [],
        "duration": 1200,
        "code": scene_id.upper(),
        "tags": tags or [],
    }


def _make_tag_resolver(mapping: dict[str, int]):
    calls: list[str] = []

    def _resolve(name: str, stash_ids=None) -> dict:
        calls.append(name)
        if name not in mapping:
            mapping[name] = max(mapping.values(), default=100) + 1
        return {"id": mapping[name], "name": name}

    return _resolve, calls


class TestSceneProvenanceHelpers(unittest.TestCase):
    def test_format_provenance_value_merges_sorts_and_handles_empty_triggers(self) -> None:
        self.assertEqual(
            format_provenance_value(
                [
                    ("Jane Doe", ["i_want_to_complete_this"]),
                    ("Alice Smith", ["i_like_this_performer"]),
                    ("Jane Doe", ["i_like_this_performer", "i_want_to_complete_this"]),
                ]
            ),
            "Alice Smith [i_like_this_performer], "
            "Jane Doe [i_like_this_performer, i_want_to_complete_this]",
        )
        self.assertEqual(
            format_provenance_value([("No Tag Entity", [])]),
            "No Tag Entity",
        )
        self.assertEqual(format_provenance_value([]), "")

    def test_strip_and_apply_provenance_to_details(self) -> None:
        # With existing description
        applied = apply_provenance_to_details(
            "Original text\n---\nMore user text",
            {"performer": "Jane Doe [Completionist]", "tag": "POV [Watch]"},
        )
        self.assertEqual(
            applied,
            "Performer: Jane Doe [Completionist]\n"
            "Tag: POV [Watch]\n"
            "--[CompleteTheStash]--\n"
            "Original text\n---\nMore user text",
        )

        # Idempotent replacement preserves user text and dashes below header
        replaced = apply_provenance_to_details(
            applied,
            {
                "performer": "Jane Doe [Completionist]",
                "studio": "NetworkA [Completionist]",
            },
        )
        self.assertEqual(
            replaced,
            "Performer: Jane Doe [Completionist]\n"
            "Studio: NetworkA [Completionist]\n"
            "--[CompleteTheStash]--\n"
            "Original text\n---\nMore user text",
        )

        # Removing all sources restores exact original text
        self.assertEqual(
            apply_provenance_to_details(replaced, {}),
            "Original text\n---\nMore user text",
        )

        # Empty / None original description keeps --[CompleteTheStash]-- delimiter
        empty_body = apply_provenance_to_details(None, {"studio": "Studio A [Tag]"})
        self.assertEqual(
            empty_body,
            "Studio: Studio A [Tag]\n--[CompleteTheStash]--",
        )
        self.assertEqual(strip_provenance_header(empty_body), "")

    def test_legacy_header_backward_compatibility_and_safe_stripping(self) -> None:
        # Legacy [CompleteTheStash] ... --- (LF and CRLF) strips cleanly
        legacy_lf = (
            "[CompleteTheStash]\n"
            "Performer: Jane Doe [Completionist]\n"
            "Studio: Studio A [Tag]\n"
            "---\n"
            "Original text\n---\nMore user text"
        )
        self.assertEqual(strip_provenance_header(legacy_lf), "Original text\n---\nMore user text")
        self.assertEqual(
            strip_provenance_header("[CompleteTheStash]\nStudio: Studio A [Tag]\n---"),
            "",
        )

        legacy_crlf = (
            "[CompleteTheStash]\r\n"
            "Performer: Jane Doe [Completionist]\r\n"
            "---\r\n"
            "Original CRLF body"
        )
        self.assertEqual(strip_provenance_header(legacy_crlf), "Original CRLF body")

        new_crlf = (
            "Performer: Jane Doe [Completionist]\r\n"
            "--[CompleteTheStash]--\r\n"
            "Original CRLF body"
        )
        self.assertEqual(strip_provenance_header(new_crlf), "Original CRLF body")

        # Legacy scene migrates details on sync, then becomes a steady-state no-op
        tag_ids = {"cts_performer": 901, "cts_studio": 902, "cts_tag": 903}
        get_tag_id = lambda name: tag_ids[name]  # noqa: E731
        legacy_scene = {
            "id": 42,
            "title": "Legacy Annotated",
            "details": "[CompleteTheStash]\nPerformer: Jane Doe [i_like]\n---\nOriginal details",
            "tags": [{"id": 10, "name": "HD"}, {"id": 901, "name": "cts_performer"}],
            "custom_fields": {"cts_performer": "Jane Doe [i_like]"},
        }
        migrate_upd = compute_scene_provenance_update(
            legacy_scene, "performer", "Jane Doe [i_like]", get_tag_id
        )
        self.assertEqual(
            migrate_upd,
            {
                "id": 42,
                "details": "Performer: Jane Doe [i_like]\n--[CompleteTheStash]--\nOriginal details",
            },
        )
        legacy_scene["details"] = migrate_upd["details"]
        self.assertIsNone(
            compute_scene_provenance_update(
                legacy_scene, "performer", "Jane Doe [i_like]", get_tag_id
            )
        )

        # Clearing last source on a legacy scene restores exact body
        legacy_clear_scene = {
            "id": 43,
            "title": "Legacy Clear",
            "details": "[CompleteTheStash]\nPerformer: Old Perf [i_like]\n---\nOriginal details",
            "tags": [{"id": 10, "name": "HD"}, {"id": 901, "name": "cts_performer"}],
            "custom_fields": {"cts_performer": "Old Perf [i_like]"},
        }
        self.assertEqual(
            compute_scene_provenance_update(
                legacy_clear_scene, "performer", None, get_tag_id
            ),
            {
                "id": 43,
                "custom_fields": {"remove": ["cts_performer"]},
                "details": "Original details",
                "tag_ids": [10],
            },
        )

        # Non-provenance user text is never stripped
        for safe_text in (
            "Normal description\n--[CompleteTheStash]--\nMore text",
            "Performer: User wrote this\nNo footer here",
            "--[CompleteTheStash]--\nBody with bare separator first",
            "Performer: Incomplete\n",
        ):
            self.assertEqual(strip_provenance_header(safe_text), safe_text)

    def test_compute_update_backfill_merge_noop_update_and_clear(self) -> None:
        tag_ids = {"cts_performer": 901, "cts_studio": 902, "cts_tag": 903}
        get_tag_id = lambda name: tag_ids[name]  # noqa: E731

        # 1) Backfill unannotated scene
        scene = {
            "id": 1,
            "title": "Scene 1",
            "details": "Original details",
            "tags": [{"id": 10, "name": "HD"}],
            "custom_fields": {},
        }
        upd = compute_scene_provenance_update(
            scene, "performer", "Jane Doe [i_like]", get_tag_id
        )
        self.assertEqual(
            upd,
            {
                "id": 1,
                "custom_fields": {"partial": {"cts_performer": "Jane Doe [i_like]"}},
                "details": "Performer: Jane Doe [i_like]\n--[CompleteTheStash]--\nOriginal details",
                "tag_ids": [10, 901],
            },
        )

        # 2) Steady-state no-op -> returns None
        annotated = {
            "id": 1,
            "title": "Scene 1",
            "details": "Performer: Jane Doe [i_like]\n--[CompleteTheStash]--\nOriginal details",
            "tags": [{"id": 10, "name": "HD"}, {"id": 901, "name": "cts_performer"}],
            "custom_fields": {"cts_performer": "Jane Doe [i_like]", "unrelated": "keep"},
        }
        self.assertIsNone(
            compute_scene_provenance_update(
                annotated, "performer", "Jane Doe [i_like]", get_tag_id
            )
        )

        # 3) Merge second source (studio) while preserving performer + unrelated fields
        merge_upd = compute_scene_provenance_update(
            annotated, "studio", "NetworkA [Completionist]", get_tag_id
        )
        self.assertEqual(
            merge_upd,
            {
                "id": 1,
                "custom_fields": {"partial": {"cts_studio": "NetworkA [Completionist]"}},
                "details": (
                    "Performer: Jane Doe [i_like]\n"
                    "Studio: NetworkA [Completionist]\n"
                    "--[CompleteTheStash]--\n"
                    "Original details"
                ),
                "tag_ids": [10, 901, 902],
            },
        )

        # 4) Update triggering tag on performer
        both = {
            "id": 1,
            "title": "Scene 1",
            "details": merge_upd["details"],
            "tags": [
                {"id": 10, "name": "HD"},
                {"id": 901, "name": "cts_performer"},
                {"id": 902, "name": "cts_studio"},
            ],
            "custom_fields": {
                "cts_performer": "Jane Doe [i_like]",
                "cts_studio": "NetworkA [Completionist]",
            },
        }
        trig_upd = compute_scene_provenance_update(
            both, "performer", "Jane Doe [i_want_to_complete_this]", get_tag_id
        )
        self.assertEqual(
            trig_upd,
            {
                "id": 1,
                "custom_fields": {"partial": {"cts_performer": "Jane Doe [i_want_to_complete_this]"}},
                "details": (
                    "Performer: Jane Doe [i_want_to_complete_this]\n"
                    "Studio: NetworkA [Completionist]\n"
                    "--[CompleteTheStash]--\n"
                    "Original details"
                ),
            },
        )

        # 5) Clear stale studio while performer remains
        clear_studio = compute_scene_provenance_update(both, "studio", None, get_tag_id)
        self.assertEqual(
            clear_studio,
            {
                "id": 1,
                "custom_fields": {"remove": ["cts_studio"]},
                "details": "Performer: Jane Doe [i_like]\n--[CompleteTheStash]--\nOriginal details",
                "tag_ids": [10, 901],
            },
        )

        # 6) Clear last remaining source -> strips header cleanly & keeps non-CTS tags
        clear_perf = compute_scene_provenance_update(annotated, "performer", None, get_tag_id)
        self.assertEqual(
            clear_perf,
            {
                "id": 1,
                "custom_fields": {"remove": ["cts_performer"]},
                "details": "Original details",
                "tag_ids": [10],
            },
        )


class TestStashCompleterProvenanceWorkflows(unittest.TestCase):
    def _base_missing_mock(self, tag_map: dict[str, int] | None = None):
        resolver, _ = _make_tag_resolver(tag_map or {})
        missing_stash = MagicMock()
        missing_stash.get_or_create_tag.side_effect = resolver
        missing_stash.find_scenes_by_stash_id.return_value = []
        missing_stash.find_studios.return_value = [{"id": 50}]
        missing_stash.create_scene.return_value = {"id": 999}
        missing_stash.find_scenes_paginated.return_value = []
        return missing_stash

    def test_process_performers_creates_updates_and_clears_stale_provenance(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        shared_scene = _make_stashbox_scene(
            "sc-new",
            title="New Shared Scene",
            details="Scene plot",
            tags=[{"name": "4K"}],
        )
        stashbox.query_scenes_by_performers.return_value = {
            "p1-sid": [shared_scene],
            "p2-sid": [shared_scene],
        }

        local_stash = MagicMock()
        local_stash.find_tag.side_effect = [{"id": "1"}, {"id": "2"}]
        local_stash.find_performers.return_value = [
            {
                "id": 1,
                "name": "Alice",
                "tags": [{"name": "i_like_this_performer"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}],
            },
            {
                "id": 2,
                "name": "Bob",
                "tags": [{"name": "i_want_to_complete_this"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}],
            },
        ]
        local_stash.find_scenes_paginated.return_value = []

        missing_stash = self._base_missing_mock({"4K": 11, "cts_performer": 901})
        missing_stash.find_scenes_by_stash_id.side_effect = [[], [{"id": 999}]]
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]},
            {"id": 20, "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}]},
        ]
        # Existing scenes:
        # - 500 has ONLY cts_performer (stale) -> should be destroyed
        # - 501 has cts_performer + cts_studio (performer stale) -> should strip cts_performer, keep cts_studio
        # - 502 has NO CTS provenance (pre-provenance/manual) -> untouched
        missing_stash.find_all_scenes_with_provenance.return_value = [
            {
                "id": 500,
                "title": "Orphaned Performer Scene",
                "details": "[CompleteTheStash]\nPerformer: Old Perf [i_like_this_performer]\n---\nBody",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-stale-only"}],
                "tags": [{"id": 11, "name": "4K"}, {"id": 901, "name": "cts_performer"}],
                "custom_fields": {"cts_performer": "Old Perf [i_like_this_performer]"},
            },
            {
                "id": 501,
                "title": "Shared Studio Scene",
                "details": (
                    "[CompleteTheStash]\n"
                    "Performer: Old Perf [i_like_this_performer]\n"
                    "Studio: Kept Studio [i_like_this_performer]\n"
                    "---\nBody"
                ),
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-stale-shared"}],
                "tags": [
                    {"id": 11, "name": "4K"},
                    {"id": 901, "name": "cts_performer"},
                    {"id": 902, "name": "cts_studio"},
                ],
                "custom_fields": {
                    "cts_performer": "Old Perf [i_like_this_performer]",
                    "cts_studio": "Kept Studio [i_like_this_performer]",
                },
            },
            {
                "id": 502,
                "title": "Pre-provenance Scene",
                "details": "Manual desc",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-manual"}],
                "tags": [{"id": 11, "name": "4K"}],
                "custom_fields": {},
            },
        ]

        completer = StashCompleter(
            {
                "performerTags": ["i_want_to_complete_this", "i_like_this_performer"],
                "stashboxEndpoint": "ep",
                "sceneExcludeTags": [],
                "enableSceneProvenance": True,
            },
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_performers()

        missing_stash.create_scene.assert_called_once()
        created_payload = missing_stash.create_scene.call_args.args[0]
        expected_val = "Alice [i_like_this_performer], Bob [i_want_to_complete_this]"
        self.assertEqual(created_payload["custom_fields"], {"cts_performer": expected_val})
        self.assertEqual(created_payload["tag_ids"], [11, 901])
        self.assertEqual(
            created_payload["details"],
            f"Performer: {expected_val}\n--[CompleteTheStash]--\nScene plot",
        )

        missing_stash.destroy_scene.assert_called_once_with(500)
        missing_stash.update_scene.assert_called_once_with(
            {
                "id": 501,
                "custom_fields": {"remove": ["cts_performer"]},
                "details": "Studio: Kept Studio [i_like_this_performer]\n--[CompleteTheStash]--\nBody",
                "tag_ids": [11, 902],
            }
        )

    def test_process_studios_sub_studio_via_parent_merge_and_clear(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.find_studio_children.return_value = [{"id": "st-child", "name": "SubStudioA"}]
        stashbox.query_scenes_by_studio.return_value = [
            _make_stashbox_scene(
                "sc-new",
                title="Child Studio Scene",
                details="New desc",
                studio_id="st-child",
                studio_name="SubStudioA",
            ),
            _make_stashbox_scene(
                "sc-existing",
                title="Existing Scene",
                details="Keep me",
                studio_id="st-parent",
                studio_name="NetworkA",
            ),
        ]

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "1"}
        local_stash.find_studios_by_tags.return_value = [
            {
                "id": 7,
                "name": "NetworkA",
                "stash_ids": [{"endpoint": "ep", "stash_id": "st-parent"}],
                "tags": [{"id": "1", "name": "Completionist"}],
            }
        ]
        local_stash.find_all_scenes.return_value = []
        local_stash.find_scenes_paginated.return_value = []

        missing_stash = self._base_missing_mock({"cts_performer": 901, "cts_studio": 902})
        missing_stash.find_all_scenes_with_provenance.return_value = [
            {
                "id": 200,
                "title": "Existing Scene",
                "details": "Performer: Jane Doe [Completionist]\n--[CompleteTheStash]--\nKeep me",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-existing"}],
                "tags": [{"id": 901, "name": "cts_performer"}],
                "custom_fields": {"cts_performer": "Jane Doe [Completionist]"},
            },
            {
                "id": 201,
                "title": "Old Studio-Only Scene",
                "details": "Studio: Removed Studio [Completionist]\n--[CompleteTheStash]--\nOld desc",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-removed-only"}],
                "tags": [{"id": 902, "name": "cts_studio"}],
                "custom_fields": {"cts_studio": "Removed Studio [Completionist]"},
            },
            {
                "id": 202,
                "title": "Shared Performer+Removed Studio Scene",
                "details": (
                    "Performer: Jane Doe [Completionist]\n"
                    "Studio: Removed Studio [Completionist]\n"
                    "--[CompleteTheStash]--\nShared desc"
                ),
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-removed-shared"}],
                "tags": [{"id": 901, "name": "cts_performer"}, {"id": 902, "name": "cts_studio"}],
                "custom_fields": {
                    "cts_performer": "Jane Doe [Completionist]",
                    "cts_studio": "Removed Studio [Completionist]",
                },
            },
            {
                "id": 203,
                "title": "Manual Pre-Provenance Scene",
                "details": "Untouched desc",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-manual"}],
                "tags": [],
                "custom_fields": {},
            },
        ]

        completer = StashCompleter(
            {
                "performerTags": ["Completionist"],
                "stashboxEndpoint": "ep",
                "sceneExcludeTags": [],
            },
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_studios()

        missing_stash.create_scene.assert_called_once()
        created_payload = missing_stash.create_scene.call_args.args[0]
        self.assertEqual(
            created_payload["custom_fields"],
            {"cts_studio": "SubStudioA (via NetworkA) [Completionist]"},
        )
        self.assertEqual(created_payload["tag_ids"], [902])
        self.assertEqual(
            created_payload["details"],
            "Studio: SubStudioA (via NetworkA) [Completionist]\n--[CompleteTheStash]--\nNew desc",
        )

        missing_stash.destroy_scene.assert_called_once_with(201)
        updates_by_id = {
            call.args[0]["id"]: call.args[0]
            for call in missing_stash.update_scene.call_args_list
        }
        self.assertEqual(set(updates_by_id.keys()), {200, 202})
        self.assertEqual(
            updates_by_id[200],
            {
                "id": 200,
                "custom_fields": {"partial": {"cts_studio": "NetworkA [Completionist]"}},
                "details": (
                    "Performer: Jane Doe [Completionist]\n"
                    "Studio: NetworkA [Completionist]\n"
                    "--[CompleteTheStash]--\nKeep me"
                ),
                "tag_ids": [901, 902],
            },
        )
        self.assertEqual(
            updates_by_id[202],
            {
                "id": 202,
                "custom_fields": {"remove": ["cts_studio"]},
                "details": "Performer: Jane Doe [Completionist]\n--[CompleteTheStash]--\nShared desc",
                "tag_ids": [901],
            },
        )

    def test_process_tags_merges_multiple_tags_and_clears_stale(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_scenes_by_tags.return_value = [
            _make_stashbox_scene(
                "sc-tag-new",
                title="Tagged Scene",
                details="Tag body",
                tags=[{"id": "sb-tag-1", "name": "POV"}, {"id": "sb-tag-2", "name": "Outdoor"}],
            )
        ]

        local_stash = MagicMock()
        local_stash.find_tag.side_effect = [
            {"id": "p1", "name": "i_like_this_tag"},
            {"id": "p2", "name": "i_want_to_complete_this"},
        ]
        local_stash.find_child_tags.side_effect = [
            [{"id": "c1", "name": "POV", "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-1"}]}],
            [{"id": "c2", "name": "Outdoor", "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-2"}]}],
        ]
        local_stash.find_all_scenes.return_value = []
        local_stash.find_scenes_paginated.return_value = []

        missing_stash = self._base_missing_mock({"POV": 12, "Outdoor": 13, "cts_studio": 902, "cts_tag": 903})
        missing_stash.find_all_scenes_with_provenance.return_value = [
            {
                "id": 300,
                "title": "Old Tag-Only Scene",
                "details": "[CompleteTheStash]\nTag: StaleTag [i_like_this_tag]\n---\nBody",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-tag-old-only"}],
                "tags": [{"id": 903, "name": "cts_tag"}],
                "custom_fields": {"cts_tag": "StaleTag [i_like_this_tag]"},
            },
            {
                "id": 301,
                "title": "Old Tag+Studio Scene",
                "details": (
                    "[CompleteTheStash]\n"
                    "Studio: StudioA\n"
                    "Tag: StaleTag [i_like_this_tag]\n"
                    "---\nBody"
                ),
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-tag-old-shared"}],
                "tags": [{"id": 902, "name": "cts_studio"}, {"id": 903, "name": "cts_tag"}],
                "custom_fields": {
                    "cts_studio": "StudioA",
                    "cts_tag": "StaleTag [i_like_this_tag]",
                },
            },
            {
                "id": 302,
                "title": "Untouched Pre-Provenance",
                "details": "Keep",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-tag-manual"}],
                "tags": [],
                "custom_fields": {},
            },
        ]

        completer = StashCompleter(
            {
                "performerTags": ["i_like_this_tag", "i_want_to_complete_this"],
                "stashboxEndpoint": "ep",
                "sceneExcludeTags": [],
            },
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_tags()

        created_payload = missing_stash.create_scene.call_args.args[0]
        expected_tag_val = "Outdoor [i_want_to_complete_this], POV [i_like_this_tag]"
        self.assertEqual(created_payload["custom_fields"], {"cts_tag": expected_tag_val})
        self.assertIn(903, created_payload["tag_ids"])
        self.assertEqual(
            created_payload["details"],
            f"Tag: {expected_tag_val}\n--[CompleteTheStash]--\nTag body",
        )
        missing_stash.destroy_scene.assert_called_once_with(300)
        missing_stash.update_scene.assert_called_once_with(
            {
                "id": 301,
                "custom_fields": {"remove": ["cts_tag"]},
                "details": "Studio: StudioA\n--[CompleteTheStash]--\nBody",
                "tag_ids": [902],
            }
        )

    def test_disabled_provenance_skips_tags_fields_headers_and_updates(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.find_studio_children.return_value = []
        stashbox.query_scenes_by_studio.return_value = [
            _make_stashbox_scene("sc-1", details="Clean desc", studio_id="st-1")
        ]

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "1"}
        local_stash.find_studios_by_tags.return_value = [
            {
                "id": 7,
                "name": "Studio",
                "stash_ids": [{"endpoint": "ep", "stash_id": "st-1"}],
                "tags": [{"id": "1", "name": "Completionist"}],
            }
        ]
        local_stash.find_all_scenes.return_value = []
        local_stash.find_scenes_paginated.return_value = []

        missing_stash = self._base_missing_mock()
        missing_stash.find_all_scenes.return_value = []

        completer = StashCompleter(
            {
                "performerTags": ["Completionist"],
                "stashboxEndpoint": "ep",
                "sceneExcludeTags": [],
                "enableSceneProvenance": False,
            },
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_studios()

        created_payload = missing_stash.create_scene.call_args.args[0]
        self.assertEqual(created_payload["details"], "Clean desc")
        self.assertEqual(created_payload["tag_ids"], [])
        self.assertNotIn("custom_fields", created_payload)
        missing_stash.find_all_scenes_with_provenance.assert_not_called()
        missing_stash.update_scene.assert_not_called()

    def test_config_enable_scene_provenance_defaults_true_and_honors_false(self) -> None:
        base_local = {
            "plugins": {
                "CompleteTheStash": {
                    "performerTags": "Completionist",
                    "missingStashAddress": "http://localhost:9998",
                    "missingStashApiKey": "key",
                }
            }
        }
        cfg_default = CompleteTheStash.get_complete_the_stash_config(base_local)
        self.assertTrue(cfg_default.enable_scene_provenance)

        base_local["plugins"]["CompleteTheStash"]["enableSceneProvenance"] = False
        cfg_disabled = CompleteTheStash.get_complete_the_stash_config(base_local)
        self.assertFalse(cfg_disabled.enable_scene_provenance)

    def test_has_source_and_any_provenance_helpers(self) -> None:
        self.assertFalse(has_any_provenance({"custom_fields": {}, "tags": [{"name": "4K"}]}))
        self.assertTrue(has_source_provenance({"custom_fields": {"cts_studio": "S"}, "tags": []}, "studio"))
        self.assertTrue(has_source_provenance({"custom_fields": {}, "tags": [{"name": "CTS_Tag"}]}, "tag"))
        self.assertTrue(has_any_provenance({"custom_fields": {}, "tags": [{"name": "cts_performer"}]}))

    def test_process_all_defers_orphan_pruning_and_runs_cleanup_once(self) -> None:
        # Track missing-Stash scene state across Performers -> Studios -> Tags -> Prune
        scene_states = {
            # Scene 600: previously had cts_studio only; Studios clears it, Tags adds cts_tag -> MUST BE KEPT
            600: {
                "id": 600,
                "title": "Transferred Studio To Tag",
                "details": "[CompleteTheStash]\nStudio: RemovedStudio [Completionist]\n---\nBody",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-transfer"}],
                "tags": [{"id": 902, "name": "cts_studio"}],
                "custom_fields": {"cts_studio": "RemovedStudio [Completionist]"},
            },
            # Scene 601: had cts_performer + cts_studio; both cleared -> MUST BE DESTROYED at final prune
            601: {
                "id": 601,
                "title": "Doubly Cleared Orphan",
                "details": (
                    "[CompleteTheStash]\n"
                    "Performer: OldPerf [Completionist]\n"
                    "Studio: OldStudio [Completionist]\n"
                    "---\nBody"
                ),
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-orphan"}],
                "tags": [{"id": 901, "name": "cts_performer"}, {"id": 902, "name": "cts_studio"}],
                "custom_fields": {
                    "cts_performer": "OldPerf [Completionist]",
                    "cts_studio": "OldStudio [Completionist]",
                },
            },
            # Scene 602: pre-provenance manual scene -> MUST NEVER BE DESTROYED
            602: {
                "id": 602,
                "title": "Manual Scene",
                "details": "No provenance",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-manual"}],
                "tags": [],
                "custom_fields": {},
            },
        }
        tag_id_to_name = {901: "cts_performer", 902: "cts_studio", 903: "cts_tag"}

        def apply_update(payload):
            scene = scene_states[payload["id"]]
            if "details" in payload:
                scene["details"] = payload["details"]
            if "tag_ids" in payload:
                scene["tags"] = [{"id": tid, "name": tag_id_to_name[tid]} for tid in payload["tag_ids"]]
            cf_op = payload.get("custom_fields") or {}
            for k, v in (cf_op.get("partial") or {}).items():
                scene["custom_fields"][k] = v
            for k in cf_op.get("remove") or []:
                scene["custom_fields"].pop(k, None)

        missing_stash = self._base_missing_mock({"cts_performer": 901, "cts_studio": 902, "cts_tag": 903})
        missing_stash.find_all_scenes_with_provenance.side_effect = lambda: [
            {**s, "tags": list(s["tags"]), "custom_fields": dict(s["custom_fields"])}
            for s in scene_states.values()
        ]
        missing_stash.update_scene.side_effect = apply_update

        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_scenes_by_tags.return_value = [
            _make_stashbox_scene(
                "sc-transfer",
                title="Transferred Studio To Tag",
                details="Body",
                tags=[{"id": "sb-tag-1", "name": "POV"}],
            )
        ]

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "tag-comp", "name": "Completionist"}
        local_stash.find_performers.return_value = []
        local_stash.find_studios_by_tags.return_value = []
        local_stash.find_child_tags.return_value = [
            {"id": "c1", "name": "POV", "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-1"}]}
        ]

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        with patch.object(completer, "_cleanup_duplicate_missing_scenes", return_value=0) as cleanup_spy:
            completer.process_all()
            cleanup_spy.assert_called_once()

        missing_stash.find_all_scenes_with_provenance.assert_called_once()
        missing_stash.destroy_scene.assert_called_once_with(601)
        self.assertEqual(scene_states[600]["custom_fields"], {"cts_tag": "POV [Completionist]"})

    def test_process_all_shares_snapshot_and_merges_provenance_on_newly_created_scene(self) -> None:
        shared_scene = _make_stashbox_scene(
            "sc-multi",
            title="Triple Match Scene",
            details="Original plot",
            studio_id="st-1",
            studio_name="Tracked Studio",
            tags=[{"id": "sb-tag-1", "name": "POV"}],
            performers=[{"performer": {"id": "p1-sid", "name": "Alice"}}],
        )
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_scenes_by_performers.return_value = {"p1-sid": [shared_scene]}
        stashbox.find_studio_children.return_value = []
        stashbox.query_scenes_by_studio.return_value = [shared_scene]
        stashbox.query_scenes_by_tags.return_value = [shared_scene]

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "t-comp", "name": "Completionist"}
        local_stash.find_performers.return_value = [
            {
                "id": 1,
                "name": "Alice",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}],
            }
        ]
        local_stash.find_studios_by_tags.return_value = [
            {
                "id": 7,
                "name": "Tracked Studio",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "st-1"}],
            }
        ]
        local_stash.find_child_tags.return_value = [
            {"id": "c1", "name": "POV", "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-1"}]}
        ]
        local_stash.find_scenes_by_stash_ids.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = self._base_missing_mock(
            {"POV": 12, "cts_performer": 901, "cts_studio": 902, "cts_tag": 903}
        )
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]}
        ]

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_all()

        # Existing missing scenes loaded only once across entire Update All run
        missing_stash.find_all_scenes_with_provenance.assert_called_once()
        # Shared scene created only once (Studios & Tags see it in shared snapshot)
        missing_stash.create_scene.assert_called_once()
        # Performers known from Performers mode are reused in Studios & Tags without re-querying
        missing_stash.find_performers_by_stash_ids.assert_called_once_with(["p1-sid"])

        # Studios & Tags updated the newly created scene's provenance while keeping cts_performer
        self.assertEqual(missing_stash.update_scene.call_count, 2)
        studio_update, tag_update = [c.args[0] for c in missing_stash.update_scene.call_args_list]
        self.assertEqual(
            studio_update,
            {
                "id": 999,
                "custom_fields": {"partial": {"cts_studio": "Tracked Studio [Completionist]"}},
                "details": (
                    "Performer: Alice [Completionist]\n"
                    "Studio: Tracked Studio [Completionist]\n"
                    "--[CompleteTheStash]--\nOriginal plot"
                ),
                "tag_ids": [12, 901, 902],
            },
        )
        self.assertEqual(
            tag_update,
            {
                "id": 999,
                "custom_fields": {"partial": {"cts_tag": "POV [Completionist]"}},
                "details": (
                    "Performer: Alice [Completionist]\n"
                    "Studio: Tracked Studio [Completionist]\n"
                    "Tag: POV [Completionist]\n"
                    "--[CompleteTheStash]--\nOriginal plot"
                ),
                "tag_ids": [12, 901, 902, 903],
            },
        )

    def test_process_all_shares_snapshot_without_provenance_preventing_duplicates(self) -> None:
        shared_scene = _make_stashbox_scene(
            "sc-dup-guard",
            title="Dup Guard Scene",
            details="Plot",
            studio_id="st-1",
            studio_name="Tracked Studio",
            performers=[{"performer": {"id": "p1-sid", "name": "Alice"}}],
        )
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_scenes_by_performers.return_value = {"p1-sid": [shared_scene]}
        stashbox.find_studio_children.return_value = []
        stashbox.query_scenes_by_studio.return_value = [shared_scene]
        stashbox.query_scenes_by_tags.return_value = []

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "t-comp", "name": "Completionist"}
        local_stash.find_performers.return_value = [
            {
                "id": 1,
                "name": "Alice",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}],
            }
        ]
        local_stash.find_studios_by_tags.return_value = [
            {
                "id": 7,
                "name": "Tracked Studio",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "st-1"}],
            }
        ]
        local_stash.find_child_tags.return_value = []
        local_stash.find_scenes_by_stash_ids.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = self._base_missing_mock()
        missing_stash.find_all_scenes.return_value = []
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]}
        ]

        completer = StashCompleter(
            {
                "performerTags": ["Completionist"],
                "stashboxEndpoint": "ep",
                "sceneExcludeTags": [],
                "enableSceneProvenance": False,
            },
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_all()

        missing_stash.find_all_scenes.assert_called_once()
        missing_stash.find_all_scenes_with_provenance.assert_not_called()
        missing_stash.create_scene.assert_called_once()
        missing_stash.update_scene.assert_not_called()

    def test_process_input_dispatches_process_all(self) -> None:
        completer = MagicMock()
        completer.stashbox_client.endpoint = "https://stashdb.org/graphql"
        CompleteTheStash.process_input({"args": {"mode": "process_all"}}, completer)
        completer.process_all.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
