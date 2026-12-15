"""Unit tests for un-stash-id'd studio/tag hierarchy descent and Strategy C sync."""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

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

from constants import LOCAL_STUDIOS_PER_PAGE  # noqa: E402
from graphql_queries import (  # noqa: E402
    LOCAL_STUDIO_HIERARCHY_FRAGMENT,
    LOCAL_STUDIO_SYNC_FRAGMENT,
    LOCAL_TAG_SYNC_FRAGMENT,
)
from LocalStashClient import LocalStashClient  # noqa: E402
from MissingStashClient import MissingStashClient  # noqa: E402
from StashboxCache import StashboxCache  # noqa: E402
from StashboxClient import StashboxClient  # noqa: E402
from StashCompleter import StashCompleter  # noqa: E402


class TestLocalStashHierarchyQueries(unittest.TestCase):
    def test_numeric_id_coercion_and_find_child_studios_query_shape(self) -> None:
        client = LocalStashClient({"scheme": "http", "host": "localhost", "port": 9999}, MagicMock())
        mock_iface = MagicMock()
        client.local_stash = mock_iface

        mock_iface.find_studio.return_value = {"id": "101", "name": "StudioGroupA"}
        mock_iface.find_tag.return_value = {"id": "201", "name": "TagGroupA"}

        client.find_studio_by_id("101")
        mock_iface.find_studio.assert_called_with(101, False, LOCAL_STUDIO_SYNC_FRAGMENT)

        client.find_studio_by_id("non-numeric-uuid")
        mock_iface.find_studio.assert_called_with(
            "non-numeric-uuid", False, LOCAL_STUDIO_SYNC_FRAGMENT
        )

        client.find_tag_by_id("201")
        mock_iface.find_tag.assert_called_with(201, False, LOCAL_TAG_SYNC_FRAGMENT)

        # find_child_studios uses MultiCriterionInput without 'depth'
        mock_iface.find_studios.side_effect = [[{"id": "102", "name": "ChildStudioA"}]]
        children = client.find_child_studios("101")
        self.assertEqual(children, [{"id": "102", "name": "ChildStudioA"}])
        mock_iface.find_studios.assert_called_once_with(
            {"parents": {"value": ["101"], "modifier": "INCLUDES"}},
            {"page": 1, "per_page": LOCAL_STUDIOS_PER_PAGE},
            fragment=LOCAL_STUDIO_HIERARCHY_FRAGMENT,
        )


class TestStudioHierarchyDescentAndCreation(unittest.TestCase):
    def test_process_studios_descends_unstashid_local_hierarchy_handles_cycles_and_no_false_warning(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        # Child ChildStudioA has StashDB child network sub-studio; grandchild has none
        stashbox.find_studio_children.side_effect = [
            [{"id": "sb-remote-sub", "name": "RemoteSubStudio"}],
            [],
        ]
        stashbox.query_scenes_by_studio.return_value = [
            {
                "id": "sc-1",
                "title": "Scene 1",
                "code": "",
                "details": "Plot",
                "release_date": "2025-01-01",
                "urls": [],
                "studio": {"id": "sb-grandchild-a", "name": "GrandchildStudioA", "parent": None},
                "images": [],
                "tags": [],
                "performers": [],
            }
        ]

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "100", "name": "SelectionTag"}
        # StudioGroupA (un-stash-id'd), plus EmptyLocal (un-stash-id'd with no children)
        local_stash.find_studios_by_tags.return_value = [
            {
                "id": "101",
                "name": "StudioGroupA",
                "stash_ids": [],
                "tags": [{"id": "100", "name": "SelectionTag"}],
                "child_studios": [{"id": "102"}, {"id": "108"}],
            },
            {
                "id": "109",
                "name": "EmptyLocal",
                "stash_ids": [],
                "tags": [{"id": "100", "name": "SelectionTag"}],
                "child_studios": [],
            },
        ]

        # StudioGroupA -> ChildStudioA -> GrandchildStudioA + cycle back to StudioGroupA (101) & duplicate (108 -> StudioGroupA)
        def child_studios_side_effect(parent_id):
            if str(parent_id) == "101":
                return [
                    {
                        "id": "102",
                        "name": "ChildStudioA",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-child-a"}],
                        "tags": [],
                        "child_studios": [{"id": "103"}],
                    },
                    {
                        "id": "108",
                        "name": "CycleNode",
                        "stash_ids": [],
                        "tags": [],
                        "child_studios": [{"id": "101"}],
                    },
                ]
            if str(parent_id) == "102":
                return [
                    {
                        "id": "103",
                        "name": "GrandchildStudioA",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-grandchild-a"}],
                        "tags": [],
                        "child_studios": [],
                    }
                ]
            if str(parent_id) == "108":
                return [
                    {
                        "id": "101",
                        "name": "StudioGroupA",
                        "stash_ids": [],
                        "tags": [{"id": "100", "name": "SelectionTag"}],
                        "child_studios": [{"id": "102"}],
                    }
                ]
            return []

        local_stash.find_child_studios.side_effect = child_studios_side_effect
        local_stash.find_scenes_by_stash_ids.return_value = []
        local_stash.find_studios_updated_paginated.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.address = "http://missing:9998"
        missing_stash.get_or_create_tag.return_value = {"id": 902, "name": "cts_studio"}
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_studios.return_value = [{"id": 50}]
        missing_stash.find_all_studios_for_sync.return_value = []
        missing_stash.create_scene.return_value = {"id": 777}
        missing_stash.find_scenes_paginated.return_value = []

        completer = StashCompleter(
            {"selectionTags": ["SelectionTag"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            logger,
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_studios()

        stashbox.query_scenes_by_studio.assert_called_once_with(
            ["sb-child-a", "sb-remote-sub", "sb-grandchild-a"]
        )
        warnings = [c.args[0] for c in logger.warning.call_args_list]
        self.assertTrue(any("EmptyLocal" in w for w in warnings))
        self.assertFalse(any("StudioGroupA" in w for w in warnings))
        self.assertIn(
            "Studio StudioGroupA has no Stashbox ID; collected local sub-studio(s) with Stashbox IDs.",
            [c.args[0] for c in logger.info.call_args_list],
        )
        created_payload = missing_stash.create_scene.call_args.args[0]
        self.assertEqual(
            created_payload["custom_fields"],
            {"cts_studio": "GrandchildStudioA (via StudioGroupA) [SelectionTag]"},
        )

    def test_primary_parent_overrides_stashdb_parent_and_falls_back_when_local_none(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_studio_image.return_value = None

        local_stash = MagicMock()
        local_stash.download_studio_image.return_value = None

        # 1) Child studio in local Stash has custom un-stash-id'd parent 'StudioGroupA' -> overrides StashDB parent
        local_stash.find_studio_by_stash_id.side_effect = [
            {
                "id": "104",
                "name": "StudioAlpha",
                "urls": [],
                "aliases": [],
                "details": "",
                "image_path": "http://local:9999/studio/104/image?default=true",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-alpha"}],
                "tags": [],
                "parent_studio": {"id": "101", "name": "StudioGroupA"},
            },
            # 2) Another studio in local Stash with NO local parent falls back to StashDB parent
            {
                "id": "105",
                "name": "StudioBeta",
                "urls": [],
                "aliases": [],
                "details": "",
                "image_path": "http://local:9999/studio/105/image?default=true",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-beta"}],
                "tags": [],
                "parent_studio": None,
            },
            None,
        ]
        local_stash.find_studio_by_id.return_value = {
            "id": "101",
            "name": "StudioGroupA",
            "urls": [],
            "aliases": ["SGA"],
            "details": "Custom grouping",
            "image_path": "http://local:9999/studio/101/image?default=true",
            "stash_ids": [],
            "tags": [],
            "parent_studio": None,
        }

        missing_stash = MagicMock()
        missing_stash.find_studios.return_value = []
        created_payloads: list[dict] = []

        def create_studio_se(payload):
            created_payloads.append(payload)
            return {"id": 500 + len(created_payloads)}

        missing_stash.create_studio.side_effect = create_studio_se

        completer = StashCompleter(
            {"selectionTags": ["SelectionTag"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            logger,
            stashbox,
            local_stash,
            missing_stash,
        )

        alpha_id = completer.get_or_create_studio_by_stash_id(
            {"id": "sb-alpha", "name": "StudioAlpha"},
            stashbox_parent={"id": "sb-other-network", "name": "Remote Network"},
        )
        self.assertEqual(alpha_id, 502)
        # Created un-stash-id'd local parent 'StudioGroupA' first (without stash_ids!), then StudioAlpha pointing to it
        self.assertEqual(created_payloads[0]["name"], "StudioGroupA")
        self.assertNotIn("stash_ids", created_payloads[0])
        self.assertEqual(created_payloads[1]["name"], "StudioAlpha")
        self.assertEqual(created_payloads[1]["parent_id"], 501)

        # Now local studio has parent_studio=None -> lazily resolves StashDB parent
        beta_id = completer.get_or_create_studio_by_stash_id(
            {"id": "sb-beta", "name": "StudioBeta"},
            stashbox_parent={"id": "sb-fallback-net", "name": "Fallback Network"},
        )
        self.assertEqual(beta_id, 504)
        self.assertEqual(created_payloads[2]["name"], "Fallback Network")
        self.assertEqual(created_payloads[3]["name"], "StudioBeta")
        self.assertEqual(created_payloads[3]["parent_id"], 503)


class TestTagHierarchyDescent(unittest.TestCase):
    def test_process_tags_descends_unstashid_groups_handles_dag_cycles_and_resolves_non_leaf_and_leaf_tags(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        lookup_map = {
            "ParentMatchedTag": "sb-parent-matched",
            "ChildNamedTag": "sb-child-named",
            "LeafNamed": "sb-leaf-named",
        }
        stashbox.find_tag_id.side_effect = lambda name: lookup_map.get(name)
        stashbox.query_scenes_by_tags.return_value = []

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "100", "name": "SelectionTag"}

        def child_tags_se(parent_id):
            pid = str(parent_id)
            if pid == "100":
                return [
                    {
                        "id": "201",
                        "name": "TagGroupA",
                        "stash_ids": [],
                        "children": [{"id": "202"}, {"id": "203"}, {"id": "207"}],
                    },
                    {
                        "id": "203",
                        "name": "TagAlpha",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-alpha"}],
                        "children": [],
                    },
                    {
                        "id": "204",
                        "name": "TagBeta",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-beta"}],
                        "children": [{"id": "205"}],
                    },
                    {
                        "id": "210",
                        "name": "ParentMatchedTag",
                        "stash_ids": [],
                        "children": [{"id": "211"}, {"id": "212"}],
                    },
                    {
                        "id": "213",
                        "name": "MissingDirectLeaf",
                        "stash_ids": [],
                        "children": [],
                    },
                ]
            if pid == "201":  # TagGroupA -> TagSubgroupB + duplicate TagAlpha + LeafNamed
                return [
                    {
                        "id": "202",
                        "name": "TagSubgroupB",
                        "stash_ids": [],
                        "children": [{"id": "206"}, {"id": "201"}],  # cycle back to 201
                    },
                    {
                        "id": "203",
                        "name": "TagAlpha",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-alpha"}],
                        "children": [],
                    },
                    {
                        "id": "207",
                        "name": "LeafNamed",
                        "stash_ids": [],
                        "children": [],
                    },
                ]
            if pid == "202":  # TagSubgroupB -> TagGamma + cycle back to TagGroupA (201)
                return [
                    {
                        "id": "206",
                        "name": "TagGamma",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-tag-gamma"}],
                        "children": [],
                    },
                    {
                        "id": "201",
                        "name": "TagGroupA",
                        "stash_ids": [],
                        "children": [],
                    },
                ]
            if pid == "204":  # TagBeta -> LocalSubtag (now also checked locally, misses -> debug only)
                return [
                    {
                        "id": "205",
                        "name": "LocalSubtag",
                        "stash_ids": [],
                        "children": [],
                    }
                ]
            if pid == "210":  # ParentMatchedTag (matched by name) -> ChildLinkedTag + ChildNamedTag
                return [
                    {
                        "id": "211",
                        "name": "ChildLinkedTag",
                        "stash_ids": [{"endpoint": "ep", "stash_id": "sb-child-linked"}],
                        "children": [],
                    },
                    {
                        "id": "212",
                        "name": "ChildNamedTag",
                        "stash_ids": [],
                        "children": [],
                    },
                ]
            return []

        local_stash.find_child_tags.side_effect = child_tags_se
        local_stash.find_tags_updated_paginated.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_all_tags_for_sync.return_value = []
        missing_stash.find_scenes_paginated.return_value = []

        completer = StashCompleter(
            {"selectionTags": ["SelectionTag"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            logger,
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_tags()

        self.assertEqual(
            {c.args[0] for c in stashbox.find_tag_id.call_args_list},
            {
                "TagGroupA",
                "ParentMatchedTag",
                "MissingDirectLeaf",
                "TagSubgroupB",
                "LeafNamed",
                "LocalSubtag",
                "ChildNamedTag",
            },
        )
        stashbox.query_scenes_by_tags.assert_called_once_with(
            [
                ("sb-tag-alpha", "TagAlpha"),
                ("sb-tag-beta", "TagBeta"),
                ("sb-parent-matched", "ParentMatchedTag"),
                ("sb-leaf-named", "LeafNamed"),
                ("sb-child-linked", "ChildLinkedTag"),
                ("sb-child-named", "ChildNamedTag"),
                ("sb-tag-gamma", "TagGamma"),
            ]
        )
        warnings = [c.args[0] for c in logger.warning.call_args_list]
        self.assertTrue(any("MissingDirectLeaf" in w for w in warnings))
        self.assertFalse(any("LocalSubtag" in w or "TagGroupA" in w or "TagSubgroupB" in w for w in warnings))


class TestStudioAndTagStrategyCSync(unittest.TestCase):
    def test_studio_sync_backfill_then_incremental_clear_parent_and_cache_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
            logger = MagicMock()
            stashbox = MagicMock(spec=StashboxClient)
            local_stash = MagicMock()
            local_stash.download_studio_image.return_value = "data:image/png;base64,bmV3"

            missing_stash = MagicMock()
            missing_stash.address = "http://missing:9998"
            missing_stash.get_or_create_tag.return_value = {"id": 888, "name": "StudioTag"}

            local_group = {
                "id": "101",
                "name": "StudioGroupA",
                "urls": ["https://group-a.example"],
                "aliases": ["SGA"],
                "details": "Custom network",
                "image_path": "http://local:9999/studio/101/image?default=true",
                "updated_at": "2026-01-13T10:00:00Z",
                "stash_ids": [],
                "tags": [],
                "parent_studio": None,
                "child_studios": [{"id": "104"}, {"id": "105"}],
            }
            local_alpha = {
                "id": "104",
                "name": "StudioAlpha",
                "urls": ["https://studio-alpha.example"],
                "aliases": ["AlphaFilms"],
                "details": "Updated bio",
                "image_path": "http://local:9999/studio/104/image?t=999",
                "updated_at": "2026-01-13T09:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-alpha"}],
                "tags": [{"id": "88", "name": "StudioTag", "stash_ids": [{"endpoint": "ep", "stash_id": "sb-stag"}]}],
                "parent_studio": {"id": "101", "name": "StudioGroupA"},
                "child_studios": [],
            }
            local_beta_unchanged = {
                "id": "105",
                "name": "StudioBeta",
                "urls": [],
                "aliases": [],
                "details": "",
                "image_path": "http://local:9999/studio/105/image?default=true",
                "updated_at": "2026-01-13T08:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-beta"}],
                "tags": [],
                "parent_studio": None,
                "child_studios": [],
            }
            # Another studio edited later that doesn't exist in missing Stash -> ignored
            local_unrelated = {
                "id": "199",
                "name": "Not In Missing",
                "urls": [],
                "aliases": [],
                "details": "",
                "image_path": "http://local:9999/studio/199/image?default=true",
                "updated_at": "2026-01-13T12:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-not-missing"}],
                "tags": [],
                "parent_studio": None,
                "child_studios": [],
            }

            missing_alpha = {
                "id": 200,
                "name": "StudioAlpha",
                "urls": [],
                "aliases": [],
                "details": "",
                "image_path": "http://missing:9998/studio/200/image?default=true",
                "updated_at": "2026-01-10T00:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-alpha"}],
                "tags": [],
                "parent_studio": None,
            }
            missing_beta = {
                "id": 201,
                "name": "StudioBeta",
                "urls": [],
                "aliases": [],
                "details": "",
                # Missing Stash has real logo while local only has default=true -> must preserve & skip update!
                "image_path": "http://missing:9998/studio/201/image?t=123",
                "updated_at": "2026-01-10T00:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-beta"}],
                "tags": [],
                "parent_studio": None,
            }

            missing_stash.find_all_studios_for_sync.return_value = [missing_alpha, missing_beta]
            missing_stash.find_studios.return_value = []
            missing_stash.create_studio.return_value = {"id": 300}
            local_stash.find_studios_updated_paginated.side_effect = [
                [local_group],  # peek initial watermark (newest updated_at = 2026-01-13T10:00:00Z)
                [local_group, local_alpha, local_beta_unchanged],  # full local pagination
            ]

            completer = StashCompleter(
                {"selectionTags": ["SelectionTag"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
                logger,
                stashbox,
                local_stash,
                missing_stash,
                cache=cache,
            )

            # 1) Initial run without watermark -> backfill
            updated_backfill = completer._sync_studios_from_local()
            self.assertEqual(updated_backfill, 1)
            missing_stash.create_studio.assert_called_once()
            self.assertEqual(missing_stash.create_studio.call_args.args[0]["name"], "StudioGroupA")
            missing_stash.update_studio.assert_called_once()
            update_payload = missing_stash.update_studio.call_args.args[0]
            self.assertEqual(update_payload["id"], 200)
            self.assertEqual(update_payload["parent_id"], 300)
            self.assertEqual(update_payload["aliases"], ["AlphaFilms"])
            self.assertEqual(update_payload["tag_ids"], [888])
            self.assertEqual(update_payload["image"], "data:image/png;base64,bmV3")

            hit, saved_wm = cache.get_metadata(
                "ep", "local_studio_sync_watermark", "http://missing:9998", ttl_seconds=None
            )
            self.assertTrue(hit)
            self.assertEqual(saved_wm, "2026-01-13T10:00:00Z")

            # 2) Incremental run with no newer studios (batch falls below watermark) -> 0 updates
            missing_stash.update_studio.reset_mock()
            local_stash.find_studios_updated_paginated.side_effect = [
                [local_alpha]  # 09:00Z < 10:00Z watermark
            ]
            self.assertEqual(completer._sync_studios_from_local(), 0)
            missing_stash.update_studio.assert_not_called()

            # 3) Incremental edit: parent 'StudioGroupA' edited & child StudioBeta re-parented or un-parented + unrelated ignored
            # Suppose StudioAlpha is removed from StudioGroupA (parent_studio=None) at 12:30Z, plus StudioGroupA edited at 12:15Z -> expands StudioBeta
            edited_alpha = {
                **local_alpha,
                "updated_at": "2026-01-13T12:30:00Z",
                "parent_studio": None,
                "image_path": "http://local:9999/studio/104/image?default=true",
            }
            edited_group = {
                **local_group,
                "updated_at": "2026-01-13T12:15:00Z",
                "child_studios": [{"id": "105"}],
            }
            local_stash.find_studios_updated_paginated.side_effect = [
                [edited_alpha, edited_group, local_unrelated, local_beta_unchanged]
            ]
            local_stash.find_child_studios.return_value = [
                {**local_beta_unchanged, "parent_studio": {"id": "101", "name": "StudioGroupA"}}
            ]

            def missing_find_studios_inc(filt, fragment=None):
                if "stash_id_endpoint" in filt:
                    sid = filt["stash_id_endpoint"]["stash_id"]
                    if sid == "sb-alpha":
                        return [missing_alpha]
                    if sid == "sb-beta":
                        return [missing_beta]
                    return []
                if filt.get("name", {}).get("value") == "StudioGroupA":
                    return [{"id": 300, "name": "StudioGroupA", "urls": [], "aliases": [], "details": "", "stash_ids": [], "tags": [], "parent_studio": None}]
                return []

            missing_stash.find_studios.side_effect = missing_find_studios_inc
            updated_inc = completer._sync_studios_from_local()
            # Updates: StudioAlpha (parent_id cleared -> None!), StudioGroupA, StudioBeta (parent_id -> 300). Unrelated skipped.
            self.assertEqual(updated_inc, 3)
            by_id = {c.args[0]["id"]: c.args[0] for c in missing_stash.update_studio.call_args_list}
            self.assertIn("parent_id", by_id[200])
            self.assertIsNone(by_id[200]["parent_id"])
            self.assertNotIn("image", by_id[200])  # default=true placeholder did not overwrite existing image
            self.assertEqual(by_id[201]["parent_id"], 300)

            hit2, saved_wm2 = cache.get_metadata(
                "ep", "local_studio_sync_watermark", "http://missing:9998", ttl_seconds=None
            )
            self.assertTrue(hit2)
            self.assertEqual(saved_wm2, "2026-01-13T12:30:00Z")

            # 4) cache.clear() resets watermark so backfill triggers again
            cache.clear()
            hit3, _ = cache.get_metadata(
                "ep", "local_studio_sync_watermark", "http://missing:9998", ttl_seconds=None
            )
            self.assertFalse(hit3)

    def test_tag_sync_backfill_incremental_newly_created_and_stash_ids_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
            logger = MagicMock()
            stashbox = MagicMock(spec=StashboxClient)
            local_stash = MagicMock()

            missing_stash = MissingStashClient("http", "missing", 9998, "k", "ep", logger)
            mock_iface = MagicMock()
            missing_stash.missing_stash = mock_iface

            local_sel_tag = {
                "id": "100",
                "name": "SelectionTag",
                "sort_name": "",
                "aliases": [],
                "description": "Selection tag",
                "updated_at": "2026-01-10T00:00:00Z",
                "stash_ids": [],
                "parents": [],
                "children": [{"id": "204"}],
            }
            local_group_tag = {
                "id": "201",
                "name": "TagGroupA",
                "sort_name": "00_group_a",
                "aliases": ["group_a"],
                "description": "Custom group",
                "updated_at": "2026-01-11T00:00:00Z",
                "stash_ids": [],
                "parents": [{"id": "100", "name": "SelectionTag"}],
                "children": [{"id": "208"}],
            }
            local_leaf_tag = {
                "id": "208",
                "name": "TagDelta",
                "sort_name": "delta",
                "aliases": ["DeltaAlias"],
                "description": "Tag desc",
                "updated_at": "2026-01-12T01:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-delta"}],
                "parents": [
                    {"id": "100", "name": "SelectionTag"},
                    {"id": "201", "name": "TagGroupA"},
                ],
                "children": [],
            }

            missing_leaf_tag = {
                "id": 801,
                "name": "TagDelta",
                "sort_name": "",
                "aliases": [],
                "description": "",
                "updated_at": "2026-01-10T00:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-delta"}],
                "parents": [],
            }

            # Initial backfill calls
            local_stash.find_tags_updated_paginated.side_effect = [
                [local_leaf_tag],  # peek initial watermark
                [local_leaf_tag, local_group_tag, local_sel_tag],  # full local pagination
            ]
            # find_all_tags_for_sync returns missing_leaf_tag; missing parent lookup finds neither at first
            mock_iface.find_tags.side_effect = [
                [missing_leaf_tag],
            ]
            mock_iface.find_tag.return_value = None
            created_tag_ids = iter([901, 902])

            def create_tag_se(payload):
                return {"id": next(created_tag_ids), "name": payload["name"], "stash_ids": payload.get("stash_ids") or []}

            mock_iface.create_tag.side_effect = create_tag_se
            mock_iface.update_tag.return_value = {"id": 801, "name": "TagDelta"}

            completer = StashCompleter(
                {"selectionTags": ["SelectionTag"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
                logger,
                stashbox,
                local_stash,
                missing_stash,
                cache=cache,
            )

            # 1) Backfill updates missing_leaf_tag and creates both TagGroupA and SelectionTag (not excluded!)
            self.assertEqual(completer._sync_tags_from_local(), 1)
            created_names = [c.args[0]["name"] for c in mock_iface.create_tag.call_args_list]
            self.assertEqual(set(created_names), {"SelectionTag", "TagGroupA"})
            # TagGroupA received parent_ids=[901] (SelectionTag)
            group_create = next(c.args[0] for c in mock_iface.create_tag.call_args_list if c.args[0]["name"] == "TagGroupA")
            self.assertEqual(group_create["parent_ids"], [901])
            update_payload = mock_iface.update_tag.call_args.args[0]
            self.assertEqual(update_payload["id"], 801)
            self.assertEqual(update_payload["sort_name"], "delta")
            self.assertEqual(update_payload["aliases"], ["DeltaAlias"])
            self.assertEqual(update_payload["description"], "Tag desc")
            self.assertEqual(update_payload["parent_ids"], [901, 902])

            # 2) Simulate get_or_create_tag creating a brand-new tag during scene creation, then incremental sync picks it up
            # Even with NO local updated_at changes! Also verify update_tag retries without stash_ids if rejected
            local_new_tag = {
                "id": "209",
                "name": "BrandNewTag",
                "sort_name": "brandnew",
                "aliases": ["BNT"],
                "description": "Synced after scene create",
                "updated_at": "2026-01-01T00:00:00Z",  # older than watermark!
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-bnt"}],
                "parents": [{"id": "100", "name": "SelectionTag"}],
                "children": [],
            }
            mock_iface.find_tags.side_effect = None
            mock_iface.find_tags.return_value = []
            mock_iface.find_tag.return_value = None
            mock_iface.create_tag.side_effect = None
            mock_iface.create_tag.return_value = {"id": 850, "name": "BrandNewTag", "stash_ids": [{"endpoint": "ep", "stash_id": "sb-bnt"}]}

            # Trigger get_or_create_tag -> queues tag ID 850 in _newly_created_tags
            got = missing_stash.get_or_create_tag(
                "BrandNewTag", stash_ids=[{"endpoint": "ep", "stash_id": "sb-bnt"}]
            )
            self.assertEqual(got["id"], 850)

            local_stash.find_tags_updated_paginated.side_effect = [[local_leaf_tag]]  # <= watermark 01:00:00
            local_stash.find_tag_by_stash_id.return_value = local_new_tag
            local_stash.find_tag_by_id.return_value = local_sel_tag
            missing_bnt_bare = {
                "id": 850,
                "name": "BrandNewTag",
                "sort_name": "",
                "aliases": [],
                "description": "",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sb-bnt"}],
                "parents": [],
            }
            missing_sel = {
                "id": 901,
                "name": "SelectionTag",
                "sort_name": "",
                "aliases": [],
                "description": "Selection tag",
                "stash_ids": [],
                "parents": [],
            }

            def missing_find_tags_inc(tag_filter, fragment=None):
                sid = tag_filter.get("stash_id_endpoint", {}).get("stash_id")
                if sid == "sb-bnt":
                    return [missing_bnt_bare]
                return []

            mock_iface.find_tags.side_effect = missing_find_tags_inc
            mock_iface.find_tag.side_effect = lambda filt, create=False, fragment=None: (
                missing_sel if filt.get("name") == "SelectionTag" else None
            )
            mock_iface.update_tag.reset_mock()
            mock_iface.update_tag.side_effect = [
                Exception("Unknown field stash_ids"),
                {"id": 850, "name": "BrandNewTag"},
            ]

            updated_inc = completer._sync_tags_from_local()
            self.assertEqual(updated_inc, 1)
            self.assertEqual(mock_iface.update_tag.call_count, 2)
            self.assertEqual(mock_iface.update_tag.call_args_list[0].args[0]["parent_ids"], [901])
            self.assertNotIn("stash_ids", mock_iface.update_tag.call_args_list[1].args[0])

            # 3) Parent edited -> expands child tags & clears parent_ids=[] when un-parented; unrelated tag ignored
            edited_group = {
                **local_group_tag,
                "updated_at": "2026-01-12T05:00:00Z",
                "children": [{"id": "208"}],
            }
            unparented_leaf = {
                **local_leaf_tag,
                "parents": [],
            }
            local_only_tag = {
                "id": "299",
                "name": "LocalOnlyTag",
                "sort_name": "",
                "aliases": [],
                "description": "",
                "updated_at": "2026-01-12T06:00:00Z",
                "stash_ids": [],
                "parents": [],
                "children": [],
            }
            local_stash.find_tags_updated_paginated.side_effect = [[local_only_tag, edited_group]]
            local_stash.find_child_tags.return_value = [unparented_leaf]
            missing_leaf_with_parents = {
                **missing_leaf_tag,
                "sort_name": "delta",
                "aliases": ["DeltaAlias"],
                "description": "Tag desc",
                "parents": [{"id": 901}, {"id": 902}],
            }
            mock_iface.find_tags.side_effect = lambda filt, fragment=None: (
                [missing_leaf_with_parents]
                if filt.get("stash_id_endpoint", {}).get("stash_id") == "sb-delta"
                else []
            )
            mock_iface.find_tag.side_effect = None
            mock_iface.find_tag.return_value = None
            mock_iface.update_tag.reset_mock()
            mock_iface.update_tag.side_effect = None
            mock_iface.update_tag.return_value = {"id": 801, "name": "TagDelta"}

            self.assertEqual(completer._sync_tags_from_local(), 1)
            mock_iface.update_tag.assert_called_once()
            self.assertEqual(mock_iface.update_tag.call_args.args[0]["id"], 801)
            self.assertEqual(mock_iface.update_tag.call_args.args[0]["parent_ids"], [])
            _, new_wm = cache.get_metadata(
                "ep", "local_tag_sync_watermark", "http://missing:9998", ttl_seconds=None
            )
            self.assertEqual(new_wm, "2026-01-12T06:00:00Z")


if __name__ == "__main__":
    unittest.main()
