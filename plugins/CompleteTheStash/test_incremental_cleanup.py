"""Unit tests for incremental duplicate cleanup and Remove Newly-Added Scenes task."""

from __future__ import annotations

import sys
import tempfile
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
from LocalStashClient import LocalStashClient  # noqa: E402
from MissingStashClient import MissingStashClient  # noqa: E402
from StashboxCache import StashboxCache  # noqa: E402
from StashboxClient import StashboxClient  # noqa: E402
from StashCompleter import StashCompleter  # noqa: E402


def _scene(
    scene_id: int,
    stash_id: str | None,
    endpoint: str = "https://stashdb.org/graphql",
    updated_at: str | None = None,
    title: str | None = None,
) -> dict:
    data: dict = {
        "id": scene_id,
        "title": title or f"Scene {scene_id}",
        "stash_ids": [{"endpoint": endpoint, "stash_id": stash_id}] if stash_id else [],
    }
    if updated_at is not None:
        data["updated_at"] = updated_at
    return data


class TestIncrementalCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.tmpdir.name) / "stashbox_cache.sqlite"
        self.cache = StashboxCache(self.cache_path)
        self.endpoint = "https://stashdb.org/graphql"

    def tearDown(self) -> None:
        self.cache.close()
        self.tmpdir.cleanup()

    def _make_completer(self, local_stash, missing_stash, stashbox=None):
        return StashCompleter(
            {
                "performerTags": ["Completionist"],
                "stashboxEndpoint": self.endpoint,
                "sceneExcludeTags": [],
            },
            MagicMock(),
            stashbox or MagicMock(spec=StashboxClient),
            local_stash,
            missing_stash,
            cache=self.cache,
        )

    def test_first_run_peeks_watermark_runs_reverse_full_sweep_and_persists_watermark(self) -> None:
        local_stash = MagicMock()
        local_stash.find_scenes_updated_paginated.return_value = [
            _scene(101, "sb-1", updated_at="2026-12-13T12:00:00-06:00")
        ]
        local_stash.find_scenes_by_stash_ids.return_value = [
            _scene(101, "sb-1"),
            _scene(102, "sb-3"),
        ]

        missing_stash = MagicMock()
        missing_stash.address = "http://missing-stash:9998"
        missing_stash.find_scenes_paginated.side_effect = [
            [
                _scene(201, "sb-1", title="Dup 1"),
                _scene(202, "sb-2", title="Keep 2"),
                _scene(203, "sb-3", title="Dup 3"),
            ]
        ]

        completer = self._make_completer(local_stash, missing_stash)
        destroyed = completer.remove_newly_added_scenes()

        self.assertEqual(destroyed, 2)
        local_stash.find_scenes_updated_paginated.assert_called_once_with(self.endpoint, 1, 1)
        local_stash.find_scenes_by_stash_ids.assert_called_once_with(
            self.endpoint, ["sb-1", "sb-2", "sb-3"]
        )
        local_stash.find_scenes_paginated.assert_not_called()
        self.assertEqual(
            [c.args[0] for c in missing_stash.destroy_scene.call_args_list],
            [201, 203],
        )

        hit, wm = self.cache.get_metadata(
            self.endpoint, "local_cleanup_watermark", "http://missing-stash:9998", ttl_seconds=None
        )
        self.assertTrue(hit)
        self.assertEqual(wm, "2026-12-13T12:00:00-06:00")

    def test_incremental_run_normalizes_timezones_handles_ties_and_advances_watermark(self) -> None:
        # Watermark = 12:00:00-06:00 (18:00:00Z)
        self.cache.set_metadata(
            self.endpoint,
            "local_cleanup_watermark",
            "http://missing-stash:9998",
            "2026-12-13T12:00:00-06:00",
            100.0,
        )

        local_stash = MagicMock()
        # 11:30:00-07:00 == 18:30:00Z (newer than 18:00:00Z despite "11:30" < "12:00"!)
        # 12:00:00-06:00 == 18:00:00Z (exact tie: must be included!)
        # 11:59:59-06:00 == 17:59:59Z (older -> stop here!)
        local_stash.find_scenes_updated_paginated.return_value = [
            _scene(10, "sb-new", updated_at="2026-12-13T11:30:00-07:00"),
            _scene(11, "sb-tie", updated_at="2026-12-13T12:00:00-06:00"),
            _scene(12, "sb-old", updated_at="2026-12-13T11:59:59-06:00"),
        ]

        missing_stash = MagicMock()
        missing_stash.address = "http://missing-stash:9998"
        missing_stash.find_scenes_by_stash_ids.return_value = [
            _scene(501, "sb-new", title="New Match"),
            _scene(502, "sb-tie", title="Tie Match"),
            _scene(502, "sb-tie", title="Tie Match"),  # duplicate in response
        ]

        completer = self._make_completer(local_stash, missing_stash)
        destroyed = completer.remove_newly_added_scenes()

        self.assertEqual(destroyed, 2)
        missing_stash.find_scenes_by_stash_ids.assert_called_once_with(["sb-new", "sb-tie"])
        self.assertEqual(
            [c.args[0] for c in missing_stash.destroy_scene.call_args_list],
            [501, 502],
        )

        hit, wm = self.cache.get_metadata(
            self.endpoint, "local_cleanup_watermark", "http://missing-stash:9998", ttl_seconds=None
        )
        self.assertTrue(hit)
        self.assertEqual(wm, "2026-12-13T11:30:00-07:00")

    def test_incremental_run_with_no_recent_scenes_skips_missing_stash_queries(self) -> None:
        self.cache.set_metadata(
            self.endpoint,
            "local_cleanup_watermark",
            "http://missing-stash:9998",
            "2026-12-13T12:00:00-06:00",
            100.0,
        )

        local_stash = MagicMock()
        local_stash.find_scenes_updated_paginated.return_value = [
            _scene(12, "sb-old", updated_at="2026-12-13T11:00:00-06:00"),
        ]
        missing_stash = MagicMock()
        missing_stash.address = "http://missing-stash:9998"

        completer = self._make_completer(local_stash, missing_stash)
        destroyed = completer.remove_newly_added_scenes()

        self.assertEqual(destroyed, 0)
        missing_stash.find_scenes_by_stash_ids.assert_not_called()
        missing_stash.destroy_scene.assert_not_called()

    def test_full_sweep_falls_back_to_legacy_scan_on_exception(self) -> None:
        local_stash = MagicMock()
        local_stash.find_scenes_updated_paginated.side_effect = Exception("unsupported")
        local_stash.find_scenes_by_stash_ids.side_effect = Exception("Unknown field stash_ids_endpoint")
        local_stash.find_scenes_paginated.return_value = [_scene(1, "sb-dup")]

        missing_stash = MagicMock()
        missing_stash.address = "http://missing-stash:9998"
        missing_stash.find_scenes_paginated.return_value = [_scene(99, "sb-dup", title="Legacy Dup")]

        completer = self._make_completer(local_stash, missing_stash)
        destroyed = completer.remove_newly_added_scenes()

        self.assertEqual(destroyed, 1)
        local_stash.find_scenes_paginated.assert_called_once()
        missing_stash.destroy_scene.assert_called_once_with(99)

    def test_missing_stash_client_batch_falls_back_to_per_id(self) -> None:
        client = MissingStashClient("http", "localhost", 9998, "key", self.endpoint, MagicMock())
        mock_iface = MagicMock()
        mock_iface.find_scenes.side_effect = [
            Exception("Unknown field stash_ids_endpoint"),
            [_scene(10, "sb-1")],
            [_scene(10, "sb-1"), _scene(11, "sb-2")],
        ]
        client.missing_stash = mock_iface

        result = client.find_scenes_by_stash_ids(["sb-1", "sb-2"])
        self.assertEqual([s["id"] for s in result], [10, 11])
        self.assertEqual(mock_iface.find_scenes.call_count, 3)

    def test_clear_cache_resets_cleanup_watermark(self) -> None:
        self.cache.set_metadata(
            self.endpoint,
            "local_cleanup_watermark",
            "http://missing-stash:9998",
            "2026-12-13T12:00:00-06:00",
            100.0,
        )
        self.cache.clear()
        hit, _ = self.cache.get_metadata(
            self.endpoint, "local_cleanup_watermark", "http://missing-stash:9998", ttl_seconds=None
        )
        self.assertFalse(hit)

    def test_process_input_remove_newly_added_scenes_makes_zero_stashbox_calls(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.endpoint = self.endpoint
        local_stash = MagicMock()
        local_stash.find_scenes_updated_paginated.return_value = []
        missing_stash = MagicMock()
        missing_stash.address = "http://missing-stash:9998"
        missing_stash.find_scenes_paginated.return_value = []

        completer = self._make_completer(local_stash, missing_stash, stashbox=stashbox)
        with patch.object(completer, "remove_newly_added_scenes", wraps=completer.remove_newly_added_scenes) as spy:
            CompleteTheStash.process_input(
                {"args": {"mode": "remove_newly_added_scenes"}},
                completer,
            )
            spy.assert_called_once()

        self.assertEqual(stashbox.method_calls, [])

    def test_local_stash_client_query_shapes(self) -> None:
        client = LocalStashClient({"scheme": "http", "host": "localhost", "port": 9999}, MagicMock())
        mock_iface = MagicMock()
        mock_iface.find_scenes.return_value = []
        client.local_stash = mock_iface

        client.find_scenes_updated_paginated(self.endpoint, 2, 100)
        first_call = mock_iface.find_scenes.call_args_list[0]
        self.assertEqual(
            first_call.args[0],
            {"stash_id_endpoint": {"endpoint": self.endpoint, "modifier": "NOT_NULL"}},
        )
        self.assertEqual(
            first_call.kwargs["filter"],
            {"page": 2, "per_page": 100, "sort": "updated_at", "direction": "DESC"},
        )
        self.assertIn("updated_at", first_call.kwargs["fragment"])

        client.find_scenes_by_stash_ids(self.endpoint, ["sb-1", "sb-2"])
        second_call = mock_iface.find_scenes.call_args_list[1]
        self.assertEqual(
            second_call.args[0],
            {
                "stash_ids_endpoint": {
                    "endpoint": self.endpoint,
                    "stash_ids": ["sb-1", "sb-2"],
                    "modifier": "EQUALS",
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
