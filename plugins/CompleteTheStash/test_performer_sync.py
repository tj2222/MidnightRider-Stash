"""Unit tests for performer sync optimizations (unchanged skipping, lazy images, bulk lookup, tag cache)."""

from __future__ import annotations

import base64
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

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

from constants import PERFORMERS_PER_PAGE, REQUEST_TIMEOUT_SECONDS  # noqa: E402
from graphql_queries import PERFORMER_SYNC_FRAGMENT  # noqa: E402
from LocalStashClient import LocalStashClient  # noqa: E402
from MissingStashClient import MissingStashClient  # noqa: E402
from StashboxCache import StashboxCache  # noqa: E402
from StashboxClient import StashboxClient  # noqa: E402
from StashCompleter import StashCompleter  # noqa: E402


class TestLazyPerformerImages(unittest.TestCase):
    def test_find_performers_skips_images_by_default_and_downloads_lazily(self) -> None:
        logger = MagicMock()
        server_connection = {
            "scheme": "http",
            "host": "localhost",
            "port": 9999,
            "apikey": "secret-key",
            "SessionCookie": {
                "Name": "session",
                "Value": "cookie-val",
                "Domain": "localhost",
                "Path": "/",
                "Secure": False,
            },
        }
        client = LocalStashClient(server_connection, logger)
        mock_iface = MagicMock()
        performer_list = [
            {"id": 1, "name": "Alice", "image_path": "http://localhost:9999/performer/1/image"},
            {"id": 2, "name": "Bob"},
        ]
        mock_iface.find_performers.return_value = performer_list
        client.local_stash = mock_iface

        with patch("LocalStashClient.requests.Session") as session_cls:
            mock_session = session_cls.return_value
            res = client.find_performers({}, {"page": 1, "per_page": 100})
            self.assertEqual(len(res), 2)
            self.assertNotIn("image", res[0])
            session_cls.assert_not_called()
            mock_session.get.assert_not_called()

            mock_response = MagicMock()
            mock_response.headers = {"Content-Type": "image/png"}
            mock_response.content = b"png-bytes"
            mock_session.get.return_value = mock_response

            data_url_1 = client.download_performer_image(res[0])
            expected_b64 = base64.b64encode(b"png-bytes").decode("utf-8")
            self.assertEqual(data_url_1, f"data:image/png;base64,{expected_b64}")

            # Reuses cached Session across multiple calls; configures cookie + ApiKey
            res[1]["image_path"] = "http://localhost:9999/performer/2/image"
            client.download_performer_image(res[1])
            session_cls.assert_called_once()
            mock_session.cookies.set.assert_called_once_with(
                "session",
                "cookie-val",
                domain="localhost",
                path="/",
                secure=False,
            )
            mock_session.headers.__setitem__.assert_called_once_with("ApiKey", "secret-key")
            self.assertEqual(mock_session.get.call_count, 2)
            mock_session.get.assert_any_call(
                "http://localhost:9999/performer/1/image", timeout=REQUEST_TIMEOUT_SECONDS
            )

            # Without image_path returns None cleanly
            self.assertIsNone(client.download_performer_image({"id": 3, "name": "NoImg"}))

            # RequestException returns None and logs error
            mock_session.get.side_effect = requests.RequestException("timeout")
            self.assertIsNone(client.download_performer_image(res[0]))
            logger.error.assert_called_once()


class TestMissingStashClientPerformersAndTags(unittest.TestCase):
    def test_find_performers_by_stash_ids_batch_and_fallback(self) -> None:
        logger = MagicMock()
        client = MissingStashClient("http", "localhost", 9998, "k", "https://stashdb.org/graphql", logger)
        mock_iface = MagicMock()
        client.missing_stash = mock_iface

        self.assertEqual(client.find_performers_by_stash_ids([]), [])
        mock_iface.find_performers.assert_not_called()

        expected = [{"id": 10, "name": "Alice"}]
        mock_iface.find_performers.return_value = expected
        result = client.find_performers_by_stash_ids(["sid-1", "sid-2"])
        self.assertEqual(result, expected)
        mock_iface.find_performers.assert_called_once_with(
            {
                "stash_ids_endpoint": {
                    "endpoint": "https://stashdb.org/graphql",
                    "stash_ids": ["sid-1", "sid-2"],
                    "modifier": "EQUALS",
                }
            },
            fragment=PERFORMER_SYNC_FRAGMENT,
        )

        # Fallback on error deduplicates performers appearing under multiple stash_ids
        mock_iface.find_performers.side_effect = [
            Exception("unsupported filter"),
            [{"id": 10, "name": "Alice"}],
            [{"id": 10, "name": "Alice"}, {"id": 20, "name": "Bob"}],
        ]
        fallback = client.find_performers_by_stash_ids(["sid-1", "sid-2"])
        self.assertEqual(fallback, [{"id": 10, "name": "Alice"}, {"id": 20, "name": "Bob"}])
        logger.warning.assert_called_once()

    def test_get_or_create_tag_memoizes_case_insensitively(self) -> None:
        logger = MagicMock()
        client = MissingStashClient("http", "localhost", 9998, "k", "ep", logger)
        mock_iface = MagicMock()
        mock_iface.find_tag.side_effect = [{"id": 5, "name": "Completionist"}, None]
        mock_iface.create_tag.return_value = {"id": 6, "name": "NewTag"}
        client.missing_stash = mock_iface

        first = client.get_or_create_tag("Completionist")
        second = client.get_or_create_tag("completionist")
        created = client.get_or_create_tag("NewTag")
        created_again = client.get_or_create_tag("newtag")

        self.assertEqual(first, {"id": 5, "name": "Completionist"})
        self.assertEqual(second, {"id": 5, "name": "Completionist"})
        self.assertEqual(created, {"id": 6, "name": "NewTag"})
        self.assertEqual(created_again, {"id": 6, "name": "NewTag"})
        self.assertEqual(mock_iface.find_tag.call_count, 2)
        mock_iface.create_tag.assert_called_once_with({"name": "NewTag"})


class TestPerformerSyncOptimizations(unittest.TestCase):
    def _build_local_and_missing(self, local_performer: dict, missing_performers: list[dict]):
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_scenes_by_performers.return_value = {
            local_performer["stash_ids"][0]["stash_id"]: []
        }

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "tag-comp"}
        local_stash.find_performers.side_effect = lambda *_args, **_kwargs: [
            dict(local_performer)
        ]
        local_stash.find_performer.side_effect = lambda pid: {
            "id": pid,
            "name": local_performer["name"],
            "scenes": [],
            "stash_ids": local_performer["stash_ids"],
        }
        local_stash.download_performer_image.return_value = "data:image/jpeg;base64,ZmFrZQ=="
        local_stash.find_scenes_paginated.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.address = "http://missing:9998"
        missing_stash.find_performers_by_stash_ids.side_effect = lambda _sids: [
            dict(p) for p in missing_performers
        ]
        missing_stash.find_performer.side_effect = lambda mid: {"id": mid, "scenes": []}
        missing_stash.get_or_create_tag.side_effect = lambda name: {"id": abs(hash(name)) % 1000, "name": name}
        missing_stash.find_all_scenes_with_provenance.return_value = []
        missing_stash.find_scenes_paginated.return_value = []
        missing_stash.update_performer.return_value = {"id": 10}
        missing_stash.create_performer.return_value = {"id": 10}
        return stashbox, local_stash, missing_stash

    def test_cached_sync_skips_unchanged_and_resyncs_on_bump_recreate_or_clear(self) -> None:
        local_perf = {
            "id": 1,
            "name": "Alice Example",
            "updated_at": "2026-12-13T10:00:00Z",
            "image_path": "http://local:9999/performer/1/image",
            "tags": [{"name": "Completionist"}, {"name": "Favorite"}],
            "stash_ids": [{"endpoint": "ep", "stash_id": "p-alice"}],
        }
        missing_records = [
            {
                "id": 200,
                "name": "Alice Example",
                "updated_at": "2026-12-12T00:00:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "p-alice"}],
            }
        ]
        stashbox, local_stash, missing_stash = self._build_local_and_missing(
            local_perf, missing_records
        )

        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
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
                cache=cache,
            )

            # 1st run: no cache entry -> updates existing performer, downloads image, resolves tags
            completer.process_performers()
            self.assertEqual(missing_stash.update_performer.call_count, 1)
            self.assertEqual(local_stash.download_performer_image.call_count, 1)
            self.assertEqual(missing_stash.get_or_create_tag.call_count, 2)
            updated_payload = missing_stash.update_performer.call_args.args[0]
            self.assertEqual(updated_payload["id"], 200)
            self.assertEqual(updated_payload["image"], "data:image/jpeg;base64,ZmFrZQ==")

            # 2nd run with equivalent timestamp in different timezone offset -> skipped completely
            local_perf["updated_at"] = "2026-12-13T04:00:00-06:00"
            completer.process_performers()
            self.assertEqual(missing_stash.update_performer.call_count, 1)
            self.assertEqual(local_stash.download_performer_image.call_count, 1)
            self.assertEqual(missing_stash.get_or_create_tag.call_count, 2)

            # 3rd run after local performer edit -> re-syncs
            local_perf["updated_at"] = "2026-12-13T12:00:00Z"
            completer.process_performers()
            self.assertEqual(missing_stash.update_performer.call_count, 2)
            self.assertEqual(local_stash.download_performer_image.call_count, 2)

            # 4th run unchanged -> skipped
            completer.process_performers()
            self.assertEqual(missing_stash.update_performer.call_count, 2)

            # 5th run when performer was recreated in missing Stash with new missing_id -> re-syncs
            missing_records[0]["id"] = 999
            completer.process_performers()
            self.assertEqual(missing_stash.update_performer.call_count, 3)

            # 6th run after cache.clear() -> re-syncs
            cache.clear()
            completer.process_performers()
            self.assertEqual(missing_stash.update_performer.call_count, 4)

    def test_create_new_performer_lazily_downloads_image_and_caches_sync(self) -> None:
        local_perf = {
            "id": 2,
            "name": "Brand New",
            "updated_at": "2026-12-13T10:00:00Z",
            "image_path": "http://local:9999/performer/2/image",
            "tags": [{"name": "Completionist"}],
            "stash_ids": [{"endpoint": "ep", "stash_id": "p-new"}],
        }
        missing_records: list[dict] = []
        stashbox, local_stash, missing_stash = self._build_local_and_missing(
            local_perf, missing_records
        )

        def create_side_effect(payload):
            created = {
                "id": 42,
                "name": payload["name"],
                "updated_at": "2026-12-13T10:00:05Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "p-new"}],
            }
            missing_records.append(created)
            return created

        missing_stash.create_performer.side_effect = create_side_effect

        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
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
                cache=cache,
            )

            completer.process_performers()
            missing_stash.create_performer.assert_called_once()
            self.assertEqual(local_stash.download_performer_image.call_count, 1)

            # Subsequent run sees created performer in missing Stash with matching cache -> skips update
            completer.process_performers()
            missing_stash.update_performer.assert_not_called()
            self.assertEqual(local_stash.download_performer_image.call_count, 1)

    def test_without_cache_compares_updated_at_timestamps(self) -> None:
        local_perf = {
            "id": 3,
            "name": "Uncached Perf",
            "updated_at": "2026-12-13T10:00:00Z",
            "image_path": "http://local:9999/performer/3/image",
            "tags": [],
            "stash_ids": [{"endpoint": "ep", "stash_id": "p-uncached"}],
        }
        missing_records = [
            {
                "id": 77,
                "name": "Uncached Perf",
                "updated_at": "2026-12-13T10:05:00Z",
                "stash_ids": [{"endpoint": "ep", "stash_id": "p-uncached"}],
            }
        ]
        stashbox, local_stash, missing_stash = self._build_local_and_missing(
            local_perf, missing_records
        )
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
            cache=None,
        )

        # local <= missing -> skip update and image download
        completer.process_performers()
        missing_stash.update_performer.assert_not_called()
        local_stash.download_performer_image.assert_not_called()

        # local > missing -> update
        local_perf["updated_at"] = "2026-12-13T10:10:00Z"
        completer.process_performers()
        self.assertEqual(missing_stash.update_performer.call_count, 1)
        self.assertEqual(local_stash.download_performer_image.call_count, 1)

        # omitted updated_at -> update
        del local_perf["updated_at"]
        completer.process_performers()
        self.assertEqual(missing_stash.update_performer.call_count, 2)

    def test_bulk_lookup_chunks_warns_duplicates_and_ensures_scene_performers(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        missing_stash = MagicMock()

        total_ids = PERFORMERS_PER_PAGE + 5
        all_ids = [f"sid-{i}" for i in range(total_ids)]
        missing_stash.find_performers_by_stash_ids.side_effect = [
            [
                {"id": 1, "stash_ids": [{"endpoint": "ep", "stash_id": "sid-0"}]},
                {"id": 2, "stash_ids": [{"endpoint": "ep", "stash_id": "sid-0"}]},
            ],
            [],
        ]

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            logger,
            stashbox,
            local_stash,
            missing_stash,
        )

        found = completer._lookup_missing_performers_by_stash_ids([*all_ids, "sid-0"])
        self.assertEqual(len(found), 1)
        self.assertEqual(found["sid-0"]["id"], 1)
        self.assertEqual(missing_stash.find_performers_by_stash_ids.call_count, 2)
        first_chunk, second_chunk = [
            call.args[0] for call in missing_stash.find_performers_by_stash_ids.call_args_list
        ]
        self.assertEqual(len(first_chunk), PERFORMERS_PER_PAGE)
        self.assertEqual(len(second_chunk), 5)
        logger.warning.assert_called_once()

        # _ensure_performers_for_scenes uses 1 bulk query and only creates missing performers
        missing_stash.find_performers_by_stash_ids.side_effect = None
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 100, "stash_ids": [{"endpoint": "ep", "stash_id": "existing-sid"}]}
        ]
        missing_stash.create_performer.return_value = {"id": 200}

        scenes = [
            {
                "id": "sc1",
                "performers": [
                    {"performer": {"id": "existing-sid", "name": "Existing", "gender": "FEMALE"}},
                    {"performer": {"id": "new-sid", "name": "New Perf", "gender": "FEMALE"}},
                ],
            }
        ]
        mapping = completer._ensure_performers_for_scenes(scenes)
        self.assertEqual(mapping, {"existing-sid": 100, "new-sid": 200})
        missing_stash.find_performers_by_stash_id.assert_not_called()
        missing_stash.create_performer.assert_called_once()
        self.assertEqual(missing_stash.create_performer.call_args.args[0]["name"], "New Perf")

    def test_completer_tag_cache_shared_across_performer_and_scene_creation(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        local_stash.download_performer_image.return_value = None
        missing_stash = MagicMock()
        missing_stash.get_or_create_tag.return_value = {"id": 55, "name": "4K"}
        missing_stash.create_performer.return_value = {"id": 10}
        missing_stash.create_scene.return_value = {"id": 20}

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

        completer.get_or_create_missing_performer(
            {"id": 1, "name": "P1", "tags": [{"name": "4K"}]},
            "p1-sid",
            existing_performer=None,
        )
        completer.create_scene(
            {
                "id": "sc-1",
                "code": "C1",
                "title": "Title",
                "urls": [],
                "release_date": None,
                "images": [],
                "details": "",
                "tags": [{"name": "4k"}],
            },
            [10],
            studio_id=None,
        )

        missing_stash.get_or_create_tag.assert_called_once_with("4K")

    def test_local_stash_find_performers_by_stash_ids_batch_and_fallback(self) -> None:
        logger = MagicMock()
        client = LocalStashClient({"scheme": "http", "host": "localhost", "port": 9999}, logger)
        mock_iface = MagicMock()
        client.local_stash = mock_iface

        self.assertEqual(client.find_performers_by_stash_ids("ep", []), [])
        mock_iface.find_performers.assert_not_called()

        expected = [{"id": 10, "name": "Alice"}]
        mock_iface.find_performers.return_value = expected
        res = client.find_performers_by_stash_ids("ep", ["sid-1", "sid-2"])
        self.assertEqual(res, expected)
        mock_iface.find_performers.assert_called_once_with(
            {
                "stash_ids_endpoint": {
                    "endpoint": "ep",
                    "stash_ids": ["sid-1", "sid-2"],
                    "modifier": "EQUALS",
                }
            }
        )

        # Fallback on error deduplicates performers across multiple stash IDs
        mock_iface.find_performers.side_effect = [
            Exception("unsupported"),
            [{"id": 10, "name": "Alice"}],
            [{"id": 10, "name": "Alice"}, {"id": 20, "name": "Bob"}],
        ]
        fallback = client.find_performers_by_stash_ids("ep", ["sid-1", "sid-2"])
        self.assertEqual(fallback, [{"id": 10, "name": "Alice"}, {"id": 20, "name": "Bob"}])
        logger.warning.assert_called_once()

    def test_ensure_performers_for_scenes_prefers_local_stash_and_falls_back_to_stashbox(self) -> None:
        logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        local_stash.download_performer_image.side_effect = lambda p: f"data:image/jpeg;base64,local-{p['id']}"

        missing_stash = MagicMock()
        missing_stash.address = "http://missing:9998"
        missing_stash.get_or_create_tag.side_effect = lambda name: {"id": 500, "name": name}

        # Existing missing performer is reused without querying local Stash; others go to local Stash first.
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "stash_ids": [{"endpoint": "ep", "stash_id": "p-existing"}]}
        ]
        local_stash.find_performers_by_stash_ids.return_value = [
            {
                "id": 201,
                "name": "Local Rich",
                "details": "Custom local bio",
                "rating100": 90,
                "updated_at": "2026-12-13T10:00:00Z",
                "image_path": "http://local:9999/performer/201/image?t=123",
                "tags": [{"name": "LocalTag"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p-local-img"}],
            },
            {
                "id": 202,
                "name": "Local Default Img",
                "details": "Copied bio even with default img",
                "updated_at": "2026-12-13T10:00:00Z",
                "image_path": "http://local:9999/performer/202/image?t=123&default=true",
                "tags": [],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p-local-default"}],
            },
            {
                "id": 203,
                "name": "Local Fails Create",
                "updated_at": "2026-12-13T10:00:00Z",
                "tags": [],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p-local-fail"}],
            },
        ]

        created_payloads: list[dict] = []

        def create_side_effect(payload):
            created_payloads.append(payload)
            if payload["name"] == "Local Fails Create" and "details" not in payload and "gender" not in payload:
                return None
            return {"id": 1000 + len(created_payloads)}

        missing_stash.create_performer.side_effect = create_side_effect

        scenes = [
            {
                "id": "sc1",
                "performers": [
                    {"performer": {"id": "p-existing", "name": "Existing", "gender": "FEMALE"}},
                    {
                        "performer": {
                            "id": "p-local-img",
                            "name": "Local Rich",
                            "gender": "FEMALE",
                            "images": [{"url": "https://stashdb.org/img-rich.jpg"}],
                        }
                    },
                    {
                        "performer": {
                            "id": "p-local-default",
                            "name": "Local Default Img",
                            "gender": "FEMALE",
                            "images": [{"url": "https://stashdb.org/img-default.jpg"}],
                        }
                    },
                    {
                        "performer": {
                            "id": "p-local-fail",
                            "name": "Local Fails Create",
                            "gender": "MALE",
                            "images": [{"url": "https://stashdb.org/img-fail.jpg"}],
                        }
                    },
                    {
                        "performer": {
                            "id": "p-remote-only",
                            "name": "Remote Only",
                            "gender": "FEMALE",
                            "disambiguation": "US",
                            "images": [{"url": "https://stashdb.org/img-remote.jpg"}],
                        }
                    },
                ],
            }
        ]

        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
            completer = StashCompleter(
                {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
                logger,
                stashbox,
                local_stash,
                missing_stash,
                cache=cache,
            )

            mapping = completer._ensure_performers_for_scenes(scenes)

            local_stash.find_performers_by_stash_ids.assert_called_once_with(
                "ep", ["p-local-img", "p-local-default", "p-local-fail", "p-remote-only"]
            )
            # Default placeholder image_path is NOT downloaded when a Stashbox fallback URL exists
            local_stash.download_performer_image.assert_called_once()
            self.assertEqual(local_stash.download_performer_image.call_args.args[0]["id"], 201)

            self.assertEqual(
                mapping,
                {
                    "p-existing": 10,
                    "p-local-img": 1001,
                    "p-local-default": 1002,
                    "p-local-fail": 1004,
                    "p-remote-only": 1005,
                },
            )

            # 1: Local Rich copied full metadata + local base64 image
            self.assertEqual(created_payloads[0]["details"], "Custom local bio")
            self.assertEqual(created_payloads[0]["rating100"], 90)
            self.assertEqual(created_payloads[0]["tag_ids"], [500])
            self.assertEqual(created_payloads[0]["image"], "data:image/jpeg;base64,local-201")

            # 2: Local Default Img kept local bio + fell back to Stashbox portrait URL
            self.assertEqual(created_payloads[1]["details"], "Copied bio even with default img")
            self.assertEqual(created_payloads[1]["image"], "https://stashdb.org/img-default.jpg")

            # 3 -> 4: Local Fails Create fell back to Stashbox payload after None return
            self.assertEqual(created_payloads[3]["gender"], "MALE")
            self.assertEqual(created_payloads[3]["image"], "https://stashdb.org/img-fail.jpg")

            # 5: Remote Only created from Stashbox
            self.assertEqual(created_payloads[4]["disambiguation"], "US")
            self.assertEqual(created_payloads[4]["image"], "https://stashdb.org/img-remote.jpg")

            # Cache recorded sync state for locally copied performers
            hit, sync_meta = cache.get_metadata(
                "ep", "performer_sync", "http://missing:9998|p-local-img", ttl_seconds=None
            )
            self.assertTrue(hit)
            self.assertEqual(sync_meta, {"missing_id": "1001", "local_updated_at": "2026-12-13T10:00:00Z"})

    def test_process_performers_ensures_costars_on_created_scenes(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        shared_scene = {
            "id": "sc-shared",
            "title": "Collab Scene",
            "code": "C1",
            "details": "",
            "release_date": "2025-01-01",
            "urls": [],
            "studio": {"id": "st-1", "name": "Studio", "parent": None},
            "images": [],
            "tags": [],
            "performers": [
                {"performer": {"id": "p1-tracked", "name": "Tracked", "gender": "FEMALE"}},
                {"performer": {"id": "p2-local-costar", "name": "Local Costar", "gender": "FEMALE", "images": [{"url": "https://stashdb.org/p2.jpg"}]}},
                {"performer": {"id": "p3-remote-costar", "name": "Remote Costar", "gender": "MALE", "images": [{"url": "https://stashdb.org/p3.jpg"}]}},
                {"performer": {"id": "p4-missing-existing", "name": "Existing Missing", "gender": "FEMALE"}},
            ],
        }
        second_scene = {
            **shared_scene,
            "id": "sc-other",
            "title": "Second Collab",
        }
        stashbox.query_scenes_by_performers.return_value = {
            "p1-tracked": [shared_scene],
            "p5-second-tracked": [second_scene],
        }

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "tag-1"}
        local_stash.find_performers.return_value = [
            {
                "id": 1,
                "name": "Tracked",
                "updated_at": "2026-12-13T00:00:00Z",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p1-tracked"}],
            },
            {
                "id": 5,
                "name": "Second Tracked",
                "updated_at": "2026-12-13T00:00:00Z",
                "tags": [{"name": "Completionist"}],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p5-second-tracked"}],
            },
        ]
        local_stash.find_performer.side_effect = [
            {"id": 1, "name": "Tracked", "scenes": [], "stash_ids": [{"endpoint": "ep", "stash_id": "p1-tracked"}]},
            {"id": 5, "name": "Second Tracked", "scenes": [], "stash_ids": [{"endpoint": "ep", "stash_id": "p5-second-tracked"}]},
        ]
        local_stash.find_performers_by_stash_ids.return_value = [
            {
                "id": 22,
                "name": "Local Costar",
                "details": "Local costar bio",
                "tags": [],
                "stash_ids": [{"endpoint": "ep", "stash_id": "p2-local-costar"}],
            }
        ]
        local_stash.download_performer_image.return_value = None
        local_stash.find_scenes_paginated.return_value = []
        local_stash.find_scenes_updated_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.address = "http://missing:9998"
        missing_stash.find_performers_by_stash_ids.side_effect = [
            # Initial bulk lookup for tracked performers
            [
                {"id": 101, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p1-tracked"}]},
                {"id": 105, "updated_at": "2026-12-14T00:00:00Z", "stash_ids": [{"endpoint": "ep", "stash_id": "p5-second-tracked"}]},
            ],
            # Co-star bulk lookup for scene 1
            [
                {"id": 104, "stash_ids": [{"endpoint": "ep", "stash_id": "p4-missing-existing"}]},
            ],
        ]
        missing_stash.find_performer.side_effect = [
            {"id": 101, "scenes": []},
            {"id": 105, "scenes": []},
        ]
        missing_stash.create_performer.side_effect = [{"id": 102}, {"id": 103}]
        missing_stash.find_scenes_by_stash_id.return_value = []
        missing_stash.find_studios.return_value = [{"id": 50}]
        missing_stash.create_scene.side_effect = [{"id": 901}, {"id": 902}]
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
        completer.process_performers()

        self.assertEqual(missing_stash.create_scene.call_count, 2)
        first_scene_payload = missing_stash.create_scene.call_args_list[0].args[0]
        self.assertEqual(first_scene_payload["performer_ids"], [101, 102, 103, 104])
        # Second scene reused cached p2/p3/p4 IDs without re-querying missing or local Stash
        self.assertEqual(missing_stash.find_performers_by_stash_ids.call_count, 2)
        local_stash.find_performers_by_stash_ids.assert_called_once_with(
            "ep", ["p2-local-costar", "p3-remote-costar"]
        )


if __name__ == "__main__":
    unittest.main()
