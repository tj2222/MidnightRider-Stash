"""Unit tests for behavioral consistency fixes across Performers, Studios, and Tags modes."""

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
from constants import LOCAL_SCENES_PER_PAGE  # noqa: E402
from graphql_queries import LOCAL_STUDIO_SYNC_FRAGMENT, SCENE_LOOKUP_FRAGMENT  # noqa: E402
from LocalStashClient import LocalStashClient  # noqa: E402
from MissingStashClient import MissingStashClient  # noqa: E402
from SceneProvenance import has_other_source_provenance  # noqa: E402
from StashboxClient import StashboxClient  # noqa: E402
from StashCompleter import StashCompleter  # noqa: E402
from StashDbClient import StashDbClient  # noqa: E402


class TestStudioNullGuard(unittest.TestCase):
    def test_create_missing_scenes_handles_none_studio(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        missing_stash = MagicMock()
        missing_stash.find_scenes_by_stash_id.return_value = []
        missing_stash.create_scene.return_value = {"id": 401}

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

        scene = {
            "id": "sc-nostudio",
            "title": "No Studio Scene",
            "code": "",
            "details": "Plot",
            "release_date": "2025-01-01",
            "urls": [],
            "studio": None,
            "images": [],
            "tags": [],
            "performers": [],
        }

        created = completer._create_missing_scenes([scene], {})
        self.assertEqual(created, ["sc-nostudio"])
        missing_stash.find_studios.assert_not_called()
        created_payload = missing_stash.create_scene.call_args.args[0]
        self.assertIsNone(created_payload["studio_id"])


class TestStudioSyncAndLocalCopy(unittest.TestCase):
    def test_get_or_create_studio_by_stash_id_renamed_cached_and_local_first(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_studio_image.return_value = "https://stashdb.org/studio-fallback.jpg"
        local_stash = MagicMock()
        local_stash.download_studio_image.return_value = "data:image/png;base64,bG9jYWw="
        missing_stash = MagicMock()
        missing_stash.get_or_create_tag.return_value = {"id": 88, "name": "StudioTag"}

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            logger,
            stashbox,
            local_stash,
            missing_stash,
        )

        # 1) Lookup in missing Stash queries by stash_id_endpoint only (so renamed studios match) and caches result
        missing_stash.find_studios.return_value = [{"id": 51}]
        sid1 = completer.get_or_create_studio_by_stash_id({"id": "st-renamed", "name": "New Name"})
        sid2 = completer.get_or_create_studio_by_stash_id({"id": "st-renamed", "name": "New Name"})
        self.assertEqual(sid1, 51)
        self.assertEqual(sid2, 51)
        missing_stash.find_studios.assert_called_once_with(
            {
                "stash_id_endpoint": {
                    "stash_id": "st-renamed",
                    "endpoint": "ep",
                    "modifier": "EQUALS",
                }
            }
        )

        # 2) Not in missing Stash, present in local Stash with custom portrait -> copies local metadata + image
        missing_stash.find_studios.return_value = []
        local_stash.find_studio_by_stash_id.return_value = {
            "id": 9,
            "name": "Local Rich Studio",
            "urls": ["https://studio.example"],
            "aliases": ["LRS"],
            "details": "Local studio description",
            "rating100": 80,
            "favorite": True,
            "ignore_auto_tag": False,
            "organized": True,
            "custom_fields": {"k": "v"},
            "image_path": "http://local:9999/studio/9/image?t=123",
            "tags": [{"id": "1", "name": "StudioTag"}],
            "stash_ids": [{"endpoint": "ep", "stash_id": "st-local"}],
        }
        missing_stash.create_studio.return_value = {"id": 62}

        sid_local = completer.get_or_create_studio_by_stash_id(
            {"id": "st-local", "name": "Remote Studio Name"}, parent_studio_id=51
        )
        self.assertEqual(sid_local, 62)
        payload_local = missing_stash.create_studio.call_args.args[0]
        self.assertEqual(payload_local["name"], "Local Rich Studio")
        self.assertEqual(payload_local["parent_id"], 51)
        self.assertEqual(payload_local["tag_ids"], [88])
        self.assertEqual(payload_local["details"], "Local studio description")
        self.assertEqual(payload_local["urls"], ["https://studio.example"])
        self.assertEqual(payload_local["image"], "data:image/png;base64,bG9jYWw=")
        stashbox.query_studio_image.assert_not_called()

        # 3) Local studio with ?default=true image_path skips download and falls back to StashDB image
        local_stash.find_studio_by_stash_id.return_value = {
            "id": 10,
            "name": "Local Default Img Studio",
            "details": "Has bio",
            "image_path": "http://local:9999/studio/10/image?t=1&default=true",
            "tags": [],
            "stash_ids": [{"endpoint": "ep", "stash_id": "st-default-img"}],
        }
        missing_stash.create_studio.return_value = {"id": 63}
        sid_default_img = completer.get_or_create_studio_by_stash_id(
            {"id": "st-default-img", "name": "Remote Name"}
        )
        self.assertEqual(sid_default_img, 63)
        self.assertEqual(local_stash.download_studio_image.call_count, 1)
        payload_def = missing_stash.create_studio.call_args.args[0]
        self.assertEqual(payload_def["details"], "Has bio")
        self.assertEqual(payload_def["image"], "https://stashdb.org/studio-fallback.jpg")

        # 4) Absent in local Stash -> falls back to Stashbox creation
        local_stash.find_studio_by_stash_id.return_value = None
        missing_stash.create_studio.return_value = {"id": 64}
        sid_remote = completer.get_or_create_studio_by_stash_id(
            {"id": "st-remote", "name": "Remote Only Studio"}
        )
        self.assertEqual(sid_remote, 64)
        payload_remote = missing_stash.create_studio.call_args.args[0]
        self.assertEqual(payload_remote["name"], "Remote Only Studio")
        self.assertEqual(payload_remote["image"], "https://stashdb.org/studio-fallback.jpg")

        # 5) Local create returns None -> falls back to Stashbox creation
        local_stash.find_studio_by_stash_id.return_value = {
            "id": 11,
            "name": "Local Create Fail",
            "image_path": "http://local:9999/studio/11/image?default=true",
            "stash_ids": [{"endpoint": "ep", "stash_id": "st-fail"}],
        }
        missing_stash.create_studio.side_effect = [None, {"id": 65}]
        sid_fail = completer.get_or_create_studio_by_stash_id(
            {"id": "st-fail", "name": "Fallback Name"}
        )
        self.assertEqual(sid_fail, 65)
        self.assertEqual(missing_stash.create_studio.call_args.args[0]["name"], "Fallback Name")

    def test_local_stash_client_studio_lookup_and_image_download(self) -> None:
        logger = MagicMock()
        client = LocalStashClient({"scheme": "http", "host": "localhost", "port": 9999}, logger)
        mock_iface = MagicMock()
        mock_iface.find_studios.return_value = [{"id": "9", "name": "Test Studio"}]
        client.local_stash = mock_iface

        studio = client.find_studio_by_stash_id("ep", "st-1")
        self.assertEqual(studio, {"id": "9", "name": "Test Studio"})
        mock_iface.find_studios.assert_called_once_with(
            {
                "stash_id_endpoint": {
                    "endpoint": "ep",
                    "stash_id": "st-1",
                    "modifier": "EQUALS",
                }
            },
            fragment=LOCAL_STUDIO_SYNC_FRAGMENT,
        )

        with patch("LocalStashClient.requests.Session") as session_cls:
            mock_resp = MagicMock()
            mock_resp.headers = {"Content-Type": "image/png"}
            mock_resp.content = b"studio-bytes"
            session_cls.return_value.get.return_value = mock_resp
            data_url = client.download_studio_image(
                {"name": "Test Studio", "image_path": "http://localhost:9999/studio/9/image"}
            )
            self.assertTrue(data_url.startswith("data:image/png;base64,"))


class TestPerformerTagResolutionUnification(unittest.TestCase):
    def test_find_selected_local_performers_warns_and_exits_early_when_no_tags(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        local_stash.find_tag.return_value = None
        missing_stash = MagicMock()

        completer = StashCompleter(
            {"performerTags": ["NonexistentTag"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            logger,
            stashbox,
            local_stash,
            missing_stash,
        )

        result = completer.find_selected_local_performers()
        self.assertEqual(result, [])
        local_stash.find_performers.assert_not_called()
        self.assertGreaterEqual(logger.warning.call_count, 2)


class TestProvenanceHelpers(unittest.TestCase):
    def test_has_other_source_provenance(self) -> None:
        self.assertFalse(
            has_other_source_provenance(
                {"custom_fields": {"cts_performer": "Alice"}, "tags": [{"name": "cts_performer"}]},
                "performer",
            )
        )
        self.assertTrue(
            has_other_source_provenance(
                {"custom_fields": {"cts_studio": "NetworkA"}, "tags": []},
                "performer",
            )
        )
        self.assertTrue(
            has_other_source_provenance(
                {"custom_fields": {}, "tags": [{"name": "CTS_Tag"}]},
                "performer",
            )
        )


class TestTargetedSceneComparisonAndLinking(unittest.TestCase):
    def test_studios_and_tags_use_targeted_local_lookup_and_skip_per_scene_check(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.find_studio_children.return_value = []
        stashbox.query_scenes_by_studio.return_value = [
            {
                "id": "sc-owned",
                "title": "Owned In Local",
                "code": "",
                "details": "",
                "release_date": "2025-01-01",
                "urls": [],
                "studio": {"id": "st-1", "name": "Studio", "parent": None},
                "images": [],
                "tags": [],
                "performers": [],
            },
            {
                "id": "sc-new",
                "title": "Truly New",
                "code": "",
                "details": "",
                "release_date": "2025-01-02",
                "urls": [],
                "studio": {"id": "st-1", "name": "Studio", "parent": None},
                "images": [],
                "tags": [],
                "performers": [],
            },
        ]

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "tag-1", "name": "Completionist"}
        local_stash.find_studios_by_tags.return_value = [
            {"id": "1", "name": "Studio", "tags": [{"name": "Completionist"}], "stash_ids": [{"endpoint": "ep", "stash_id": "st-1"}]}
        ]
        local_stash.find_scenes_by_stash_ids.return_value = [
            {"id": "900", "stash_ids": [{"endpoint": "ep", "stash_id": "sc-owned"}]}
        ]
        local_stash.find_studio_by_stash_id.return_value = None
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_studios.return_value = [{"id": 50}]
        missing_stash.create_scene.return_value = {"id": 701}
        missing_stash.find_scenes_paginated.return_value = []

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

        local_stash.find_all_scenes.assert_not_called()
        local_stash.find_scenes_by_stash_ids.assert_called_once_with("ep", ["sc-owned", "sc-new"])
        missing_stash.find_scenes_by_stash_id.assert_not_called()
        missing_stash.create_scene.assert_called_once()
        self.assertEqual(missing_stash.create_scene.call_args.args[0]["title"], "Truly New")

        # Targeted lookup failure falls back to find_all_scenes across chunked tags
        local_stash.find_scenes_by_stash_ids.side_effect = Exception("unsupported")
        local_stash.find_all_scenes.return_value = [
            {"id": "900", "stash_ids": [{"endpoint": "ep", "stash_id": "sc-owned"}]}
        ]
        local_stash.find_child_tags.return_value = [
            {"id": "2", "name": "T", "stash_ids": [{"endpoint": "ep", "stash_id": "t-1"}]}
        ]
        stashbox.query_scenes_by_tags.return_value = stashbox.query_scenes_by_studio.return_value
        completer.process_tags()
        local_stash.find_all_scenes.assert_called_once()
        self.assertEqual(missing_stash.create_scene.call_count, 2)

    def test_targeted_lookup_chunks_and_performer_mode_skips_unlinked_local_scene(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        missing_stash = MagicMock()

        total = LOCAL_SCENES_PER_PAGE + 5
        ids = [f"sc-{i}" for i in range(total)]
        local_stash.find_scenes_by_stash_ids.side_effect = [
            [{"id": 1, "stash_ids": [{"endpoint": "ep", "stash_id": "sc-0"}]}],
            [],
        ]
        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        matched = completer._find_local_scene_stash_ids(ids)
        self.assertEqual(matched, {"sc-0"})
        self.assertEqual(
            [len(c.args[1]) for c in local_stash.find_scenes_by_stash_ids.call_args_list],
            [LOCAL_SCENES_PER_PAGE, 5],
        )

        # Performer mode skips scenes already in local Stash even if performer wasn't linked locally
        local_stash.find_tag.return_value = {"id": "1", "name": "Completionist"}
        local_stash.find_performers.return_value = [
            {
                "id": 1,
                "name": "Alice",
                "updated_at": "2026-12-14T00:00:00Z",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}],
            }
        ]
        missing_stash.address = "http://missing:9998"
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]}
        ]
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_scenes_paginated.return_value = []
        stashbox.query_scenes_by_performers.return_value = {
            "p1-sid": [
                {
                    "id": "sc-unlinked-local",
                    "title": "Already Owned Locally",
                    "tags": [],
                    "performers": [],
                    "studio": None,
                }
            ]
        }
        local_stash.find_scenes_by_stash_ids.side_effect = None
        local_stash.find_scenes_by_stash_ids.return_value = [
            {"id": 99, "stash_ids": [{"endpoint": "ep", "stash_id": "sc-unlinked-local"}]}
        ]
        local_stash.find_scenes_updated_paginated.return_value = []
        completer.process_performers()
        missing_stash.create_scene.assert_not_called()

    def test_create_missing_scenes_links_performers_on_existing_scene(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        missing_stash = MagicMock()
        missing_stash.find_scenes_by_stash_id.return_value = [
            {"id": 500, "title": "Orphaned", "performers": [{"id": 10}]}
        ]

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )

        scene = {
            "id": "sc-existing",
            "title": "Orphaned",
            "tags": [],
            "studio": None,
            "performers": [
                {"performer": {"id": "p1-sid"}},
                {"performer": {"id": "p2-sid"}},
            ],
        }
        created = completer._create_missing_scenes([scene], {"p1-sid": 10, "p2-sid": 20})
        self.assertEqual(created, [])
        missing_stash.create_scene.assert_not_called()
        missing_stash.update_scene.assert_called_once_with(
            {"id": 500, "performer_ids": [10, 20]}
        )


class TestConfigParsing(unittest.TestCase):
    def test_get_complete_the_stash_config_selection_tags_and_whitespace(self) -> None:
        base_local = {
            "plugins": {
                "CompleteTheStash": {
                    "missingStashAddress": "http://localhost:9998",
                    "missingStashApiKey": "key",
                }
            }
        }
        with self.assertRaisesRegex(ValueError, "Selection tags"):
            CompleteTheStash.get_complete_the_stash_config(base_local, require_selection_tags=True)

        cfg_optional = CompleteTheStash.get_complete_the_stash_config(
            base_local, require_selection_tags=False
        )
        self.assertEqual(cfg_optional.selection_tags, [])
        self.assertEqual(cfg_optional.scene_exclude_tags, [])

        base_local["plugins"]["CompleteTheStash"]["performerTags"] = " TagA , , TagB , "
        base_local["plugins"]["CompleteTheStash"]["sceneExcludeTags"] = " , Compilation , VR "
        cfg_trimmed = CompleteTheStash.get_complete_the_stash_config(base_local)
        self.assertEqual(cfg_trimmed.selection_tags, ["TagA", "TagB"])
        self.assertEqual(cfg_trimmed.scene_exclude_tags, ["Compilation", "VR"])

        # StashCompleter._get_selection_tags supports both selectionTags and legacy performerTags
        c_new = StashCompleter({"selectionTags": ["S1"], "performerTags": ["Legacy"]}, MagicMock(), MagicMock(), MagicMock(), MagicMock())
        c_legacy = StashCompleter({"performerTags": ["Legacy"]}, MagicMock(), MagicMock(), MagicMock(), MagicMock())
        c_explicit_empty = StashCompleter({"selectionTags": [], "performerTags": ["Legacy"]}, MagicMock(), MagicMock(), MagicMock(), MagicMock())
        self.assertEqual(c_new._get_selection_tags(), ["S1"])
        self.assertEqual(c_legacy._get_selection_tags(), ["Legacy"])
        self.assertEqual(c_explicit_empty._get_selection_tags(), [])

    def test_plugin_yml_has_no_unquoted_colon_in_plain_scalars(self) -> None:
        yml_path = PLUGIN_DIR / "CompleteTheStash.yml"
        for line_no, raw in enumerate(yml_path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            _, _, value = stripped.partition(":")
            val = value.strip()
            if not val or val.startswith(('"', "'")):
                continue
            self.assertNotIn(
                ": ",
                val,
                f"Unquoted ': ' in YAML scalar at {yml_path.name}:{line_no}: {raw}",
            )


class TestTagStashIdsAssignment(unittest.TestCase):
    def test_missing_stash_client_get_or_create_tag_with_stash_ids_and_fallbacks(self) -> None:
        logger = MagicMock()
        client = MissingStashClient("http", "localhost", 9998, "k", "https://stashdb.org/graphql", logger)
        mock_iface = MagicMock()
        client.missing_stash = mock_iface

        sid_list = [{"endpoint": "https://stashdb.org/graphql", "stash_id": "tag-uuid-1"}]

        # 1) Found by stash_id_endpoint even if local name differs (e.g., renamed tag)
        mock_iface.find_tags.return_value = [{"id": 70, "name": "RenamedLocalTag"}]
        found = client.get_or_create_tag("RemoteTagName", stash_ids=sid_list)
        self.assertEqual(found, {"id": 70, "name": "RenamedLocalTag"})
        mock_iface.find_tags.assert_called_once_with(
            {
                "stash_id_endpoint": {
                    "endpoint": "https://stashdb.org/graphql",
                    "stash_id": "tag-uuid-1",
                    "modifier": "EQUALS",
                }
            },
            fragment="id name",
        )
        mock_iface.find_tag.assert_not_called()
        mock_iface.create_tag.assert_not_called()

        # Cached by (endpoint, stash_id) and by both remote & resolved local name
        self.assertEqual(client.get_or_create_tag("DifferentCase", stash_ids=sid_list), found)
        self.assertEqual(client.get_or_create_tag("renamedlocaltag"), found)
        self.assertEqual(mock_iface.find_tags.call_count, 1)

        # 2) Not found anywhere -> creates with stash_ids
        mock_iface.find_tags.return_value = []
        mock_iface.find_tag.return_value = None
        mock_iface.create_tag.return_value = {"id": 71, "name": "CreatedWithSid"}
        sid2 = [{"endpoint": "https://stashdb.org/graphql", "stash_id": "tag-uuid-2"}]
        created = client.get_or_create_tag("CreatedWithSid", stash_ids=sid2)
        self.assertEqual(created, {"id": 71, "name": "CreatedWithSid"})
        mock_iface.create_tag.assert_called_once_with(
            {"name": "CreatedWithSid", "stash_ids": sid2}
        )

        # 3) Falls back gracefully if find_tags(stash_id_endpoint) or create_tag(stash_ids) errors
        mock_iface.find_tags.side_effect = Exception("Unknown field stash_id_endpoint")
        mock_iface.find_tag.return_value = None
        mock_iface.create_tag.side_effect = [
            Exception("Unknown field stash_ids"),
            {"id": 72, "name": "FallbackTag"},
        ]
        sid3 = [{"endpoint": "https://stashdb.org/graphql", "stash_id": "tag-uuid-3"}]
        fallback = client.get_or_create_tag("FallbackTag", stash_ids=sid3)
        self.assertEqual(fallback, {"id": 72, "name": "FallbackTag"})
        self.assertEqual(
            mock_iface.create_tag.call_args_list[-1].args[0],
            {"name": "FallbackTag"},
        )
        logger.warning.assert_called_once()

    def test_completer_forwards_tag_stash_ids_in_scenes_performers_and_studios(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        local_stash.download_performer_image.return_value = None
        local_stash.download_studio_image.return_value = None
        missing_stash = MagicMock()
        calls: list[tuple[str, list[dict[str, str]] | None]] = []

        def tag_resolver(name: str, stash_ids=None):
            calls.append((name, stash_ids))
            return {"id": 100 + len(calls), "name": name}

        missing_stash.get_or_create_tag.side_effect = tag_resolver
        missing_stash.create_scene.return_value = {"id": 900}

        completer = StashCompleter(
            {
                "performerTags": ["Completionist"],
                "stashboxEndpoint": "https://stashdb.org/graphql",
                "sceneExcludeTags": [],
                "enableSceneProvenance": True,
            },
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )

        # Scene creation forwards StashDB id, TPDB uuid, and leaves name-only & cts_* tags without stash_ids
        completer.create_scene(
            {
                "id": "sc-1",
                "code": "",
                "title": "Scene Tags",
                "urls": [],
                "release_date": None,
                "images": [],
                "details": "",
                "tags": [
                    {"id": "sb-tag-uuid", "name": "StashDbTag"},
                    {"uuid": "tpdb-tag-uuid", "name": "TpdbTag"},
                    {"name": "NameOnlyTag"},
                ],
            },
            [],
            studio_id=None,
            provenance_source="performer",
            provenance_value="Alice [Completionist]",
        )
        self.assertEqual(
            calls,
            [
                (
                    "StashDbTag",
                    [{"endpoint": "https://stashdb.org/graphql", "stash_id": "sb-tag-uuid"}],
                ),
                (
                    "TpdbTag",
                    [{"endpoint": "https://stashdb.org/graphql", "stash_id": "tpdb-tag-uuid"}],
                ),
                ("NameOnlyTag", None),
                ("cts_performer", None),
            ],
        )

        # Performer and studio conversion forward tag["stash_ids"] from local entities
        calls.clear()
        completer._convert_local_performer_to_missing_stash_input(
            {
                "id": 1,
                "name": "Alice",
                "tags": [
                    {
                        "name": "LocalPerfTag",
                        "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "perf-tag-1"}],
                    }
                ],
            }
        )
        completer._convert_local_studio_to_missing_stash_input(
            {
                "name": "StudioOne",
                "tags": [
                    {
                        "name": "LocalStudioTag",
                        "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "studio-tag-1"}],
                    }
                ],
            },
            "st-1",
        )
        self.assertEqual(
            calls,
            [
                (
                    "LocalPerfTag",
                    [{"endpoint": "https://stashdb.org/graphql", "stash_id": "perf-tag-1"}],
                ),
                (
                    "LocalStudioTag",
                    [{"endpoint": "https://stashdb.org/graphql", "stash_id": "studio-tag-1"}],
                ),
            ],
        )


class TestBulkPerformersProgressAndLogging(unittest.TestCase):
    def test_missing_stash_client_find_scenes_by_stash_id_uses_lookup_fragment(self) -> None:
        client = MissingStashClient("http", "localhost", 9998, "k", "ep", MagicMock())
        mock_iface = MagicMock()
        mock_iface.find_scenes.return_value = []
        client.missing_stash = mock_iface

        client.find_scenes_by_stash_id("sc-1")
        mock_iface.find_scenes.assert_called_once_with(
            {
                "stash_id_endpoint": {
                    "stash_id": "sc-1",
                    "endpoint": "ep",
                    "modifier": "EQUALS",
                }
            },
            fragment=SCENE_LOOKUP_FRAGMENT,
        )

    def test_process_performers_is_bulkified_deduplicates_and_uses_targeted_lookups(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        shared_new = {
            "id": "sc-new-shared",
            "title": "Shared Missing Scene",
            "code": "",
            "details": "Plot",
            "release_date": "2025-02-01",
            "urls": [],
            "studio": None,
            "images": [],
            "tags": [],
            "performers": [
                {"performer": {"id": "p1-sid", "name": "Alice"}},
                {"performer": {"id": "p2-sid", "name": "Bob"}},
            ],
        }
        already_missing = {
            "id": "sc-already-missing",
            "title": "Already Missing",
            "code": "",
            "details": "",
            "release_date": None,
            "urls": [],
            "studio": None,
            "images": [],
            "tags": [],
            "performers": [],
        }
        owned_locally = {
            "id": "sc-owned-local",
            "title": "Owned Locally",
            "code": "",
            "details": "",
            "release_date": None,
            "urls": [],
            "studio": None,
            "images": [],
            "tags": [],
            "performers": [],
        }
        stashbox.query_scenes_by_performers.return_value = {
            "p1-sid": [shared_new, already_missing],
            "p2-sid": [shared_new, owned_locally],
        }

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "t1", "name": "Completionist"}
        local_stash.find_performers.return_value = [
            {
                "id": 1,
                "name": "Alice",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}],
            },
            {
                "id": 2,
                "name": "Bob",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}],
            },
        ]
        local_stash.find_scenes_by_stash_ids.return_value = [
            {"id": 888, "stash_ids": [{"endpoint": "ep", "stash_id": "sc-owned-local"}]}
        ]
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.address = "http://missing:9998"
        missing_stash.get_or_create_tag.return_value = {"id": 901, "name": "cts_performer"}
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]},
            {"id": 20, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}]},
        ]
        missing_stash.find_all_scenes_with_provenance.return_value = [
            {
                "id": 500,
                "title": "Already Missing",
                "details": "[CompleteTheStash]\nPerformer: Alice [Completionist]\n---\n",
                "stash_ids": [{"endpoint": "ep", "stash_id": "sc-already-missing"}],
                "tags": [{"id": 901, "name": "cts_performer"}],
                "custom_fields": {"cts_performer": "Alice [Completionist]"},
            }
        ]
        missing_stash.create_scene.return_value = {"id": 999}
        missing_stash.find_scenes_paginated.return_value = []

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_performers()

        self.assertFalse(hasattr(completer, "process_performer"))
        self.assertFalse(hasattr(completer, "_destroy_obsolete_scenes"))
        self.assertFalse(hasattr(completer, "compare_scenes"))
        self.assertFalse(hasattr(completer, "_log_performer_summary"))
        self.assertFalse(hasattr(LocalStashClient, "find_performer"))
        self.assertFalse(hasattr(MissingStashClient, "find_performer"))
        missing_stash.find_scenes_by_stash_id.assert_not_called()
        missing_stash.create_scene.assert_called_once()
        self.assertEqual(missing_stash.create_scene.call_args.args[0]["title"], "Shared Missing Scene")
        local_stash.find_scenes_by_stash_ids.assert_called_once_with(
            "ep", ["sc-new-shared", "sc-owned-local"]
        )

    def test_progress_is_monotonic_across_all_modes(self) -> None:
        def make_scene(sid: str, studio_id: str = "st-1", tag_id: str = "tag-1") -> dict:
            return {
                "id": sid,
                "title": f"Scene {sid}",
                "code": "",
                "details": "",
                "release_date": "2025-01-01",
                "urls": [],
                "studio": {"id": studio_id, "name": "Studio 1", "parent": None},
                "images": [],
                "tags": [{"id": tag_id, "name": "TagOne"}],
                "performers": [
                    {"performer": {"id": "p1-sid", "name": "Alice"}},
                    {"performer": {"id": "p2-sid", "name": "Bob"}},
                ],
            }

        def build_completer():
            logger = MagicMock()
            stashbox = MagicMock(spec=StashboxClient)
            stashbox.query_scenes_by_performers.return_value = {
                "p1-sid": [make_scene("sc-p1"), make_scene("sc-p2")],
                "p2-sid": [make_scene("sc-p3")],
            }
            stashbox.find_studio_children.return_value = []
            stashbox.query_scenes_by_studio.return_value = [make_scene("sc-st1")]
            stashbox.query_scenes_by_tags.return_value = [make_scene("sc-tg1")]

            local_stash = MagicMock()
            local_stash.find_tag.return_value = {"id": "1", "name": "Completionist"}
            local_stash.find_performers.return_value = [
                {"id": 1, "name": "Alice", "tags": [{"name": "Completionist"}], "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]},
                {"id": 2, "name": "Bob", "tags": [{"name": "Completionist"}], "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}]},
            ]
            local_stash.find_studios_by_tags.return_value = [
                {"id": "1", "name": "Studio 1", "tags": [{"name": "Completionist"}], "stash_ids": [{"endpoint": "ep", "stash_id": "st-1"}]}
            ]
            local_stash.find_child_tags.return_value = [
                {"id": "c1", "name": "TagOne", "stash_ids": [{"endpoint": "ep", "stash_id": "tag-1"}]}
            ]
            local_stash.find_scenes_by_stash_ids.return_value = []
            local_stash.find_scenes_updated_paginated.return_value = []

            missing_stash = MagicMock()
            missing_stash.address = "http://missing:9998"
            missing_stash.get_or_create_tag.side_effect = lambda name, stash_ids=None: {"id": abs(hash(name)) % 1000, "name": name}
            missing_stash.find_performers_by_stash_ids.return_value = [
                {"id": 10, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]},
                {"id": 20, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}]},
            ]
            missing_stash.find_studios.return_value = [{"id": 50}]
            missing_stash.find_all_scenes_with_provenance.return_value = []
            missing_stash.create_scene.side_effect = lambda payload: {"id": abs(hash(payload["title"])) % 10000}
            missing_stash.find_scenes_paginated.return_value = []

            completer = StashCompleter(
                {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
                logger,
                stashbox,
                local_stash,
                missing_stash,
            )
            return completer, logger

        for runner in (
            lambda c: c.process_performers(),
            lambda c: c.process_studios(),
            lambda c: c.process_tags(),
            lambda c: c.process_all(),
        ):
            completer, logger = build_completer()
            runner(completer)
            values = [call.args[0] for call in logger.progress.call_args_list]
            self.assertGreater(len(values), 0)
            self.assertEqual(values[-1], 1.0)
            for prev, curr in zip(values, values[1:]):
                self.assertLessEqual(prev, curr)
                self.assertGreaterEqual(prev, 0.0)
                self.assertLessEqual(curr, 1.0)

    def test_stashdb_missing_studio_image_logs_debug_not_error(self) -> None:
        client = StashDbClient("https://stashdb.org/graphql", "api-key")
        with (
            patch.object(
                client,
                "_gql_query",
                return_value={"data": {"findStudio": {"id": "st-no-img", "images": []}}},
            ),
            patch("StashDbClient.logger") as mock_logger,
        ):
            result = client.query_studio_image("st-no-img")

        self.assertIsNone(result)
        mock_logger.debug.assert_any_call(
            "No image found for studio with Stash ID st-no-img."
        )
        mock_logger.error.assert_not_called()

    def test_early_return_cleanup_and_empty_selection_logging_consistency(self) -> None:
        def make_empty_completer():
            logger = MagicMock()
            stashbox = MagicMock(spec=StashboxClient)
            local_stash = MagicMock()
            local_stash.find_tag.return_value = {"id": "1", "name": "Completionist"}
            local_stash.find_performers.return_value = []
            local_stash.find_studios_by_tags.return_value = []
            local_stash.find_child_tags.return_value = []
            missing_stash = MagicMock()
            missing_stash.find_all_scenes_with_provenance.return_value = []
            completer = StashCompleter(
                {"selectionTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
                logger,
                stashbox,
                local_stash,
                missing_stash,
            )
            return completer, logger, local_stash

        # 1) Performers: empty query result vs no stashbox IDs
        for method_name in ("process_performers", "process_studios", "process_tags"):
            completer, logger, _ = make_empty_completer()
            with patch.object(completer, "_cleanup_duplicate_missing_scenes", return_value=0) as cleanup_spy:
                getattr(completer, method_name)(run_cleanup=True)
                cleanup_spy.assert_called_once()
                self.assertEqual(logger.progress.call_args_list[-1].args[0], 1.0)

            completer2, _, _ = make_empty_completer()
            with patch.object(completer2, "_cleanup_duplicate_missing_scenes", return_value=0) as cleanup_spy:
                getattr(completer2, method_name)(run_cleanup=False)
                cleanup_spy.assert_not_called()

        # Performers logs distinguish empty tag matches from missing stashbox IDs
        completer_empty, logger_empty, _ = make_empty_completer()
        with patch.object(completer_empty, "_cleanup_duplicate_missing_scenes", return_value=0):
            completer_empty.process_performers()
        self.assertIn(
            "No performers found with configured tags.",
            [c.args[0] for c in logger_empty.info.call_args_list],
        )

        completer_no_sid, logger_no_sid, local_no_sid = make_empty_completer()
        local_no_sid.find_performers.return_value = [
            {"id": 1, "name": "NoSid", "tags": [{"name": "Completionist"}], "stash_ids": []}
        ]
        with patch.object(completer_no_sid, "_cleanup_duplicate_missing_scenes", return_value=0) as cleanup_spy:
            completer_no_sid.process_performers()
            cleanup_spy.assert_called_once()
        self.assertIn(
            "No performers with valid Stashbox IDs found.",
            [c.args[0] for c in logger_no_sid.info.call_args_list],
        )

    def test_process_studios_deduplicates_studio_ids_while_preserving_provenance(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.find_studio_children.side_effect = [
            [{"id": "st-child", "name": "Child Studio"}],
            [],
        ]
        stashbox.query_scenes_by_studio.return_value = [
            {
                "id": "sc-child",
                "title": "Child Scene",
                "code": "",
                "details": "",
                "release_date": "2025-01-01",
                "urls": [],
                "studio": {"id": "st-child", "name": "Child Studio", "parent": None},
                "images": [],
                "tags": [],
                "performers": [],
            }
        ]

        local_stash = MagicMock()
        local_stash.find_tag.side_effect = [
            {"id": "1", "name": "TagA"},
            {"id": "2", "name": "TagB"},
        ]
        local_stash.find_studios_by_tags.return_value = [
            {
                "id": "10",
                "name": "Parent Studio",
                "tags": [{"name": "TagA"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "st-parent"}],
            },
            {
                "id": "11",
                "name": "Child Studio",
                "tags": [{"name": "TagB"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "st-child"}],
            },
        ]
        local_stash.find_scenes_by_stash_ids.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.address = "http://missing:9998"
        missing_stash.get_or_create_tag.return_value = {"id": 902, "name": "cts_studio"}
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_studios.return_value = [{"id": 50}]
        missing_stash.create_scene.return_value = {"id": 999}
        missing_stash.find_scenes_paginated.return_value = []

        completer = StashCompleter(
            {"selectionTags": ["TagA", "TagB"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_studios()

        stashbox.query_scenes_by_studio.assert_called_once_with(["st-parent", "st-child"])
        created_payload = missing_stash.create_scene.call_args.args[0]
        self.assertEqual(
            created_payload["custom_fields"],
            {"cts_studio": "Child Studio [TagB], Child Studio (via Parent Studio) [TagA]"},
        )


if __name__ == "__main__":
    unittest.main()
