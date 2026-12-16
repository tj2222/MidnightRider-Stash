"""Unit tests for RateLimiter, StashboxCache, StashDbClient, and plugin batching."""

from __future__ import annotations

import json
import sqlite3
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

import requests  # noqa: E402

import CompleteTheStash  # noqa: E402
import constants  # noqa: E402
from LocalStashClient import LocalStashClient  # noqa: E402
from RateLimiter import SlidingWindowRateLimiter  # noqa: E402
from StashboxCache import StashboxCache, parse_iso_timestamp  # noqa: E402
from StashboxClient import StashboxClient  # noqa: E402
from StashCompleter import StashCompleter  # noqa: E402
from StashDbClient import StashDbClient  # noqa: E402
from TpdbClient import TpdbClient  # noqa: E402


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: dict | None = None,
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text or (json.dumps(json_data) if json_data is not None else "")

    def json(self) -> dict:
        if self._json_data is None:
            raise ValueError("No JSON payload")
        return self._json_data


class FakeSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict] = []

    def post(self, url: str, json=None, headers=None, timeout=None):  # noqa: A002
        call = {
            "url": url,
            "query": (json or {}).get("query"),
            "variables": (json or {}).get("variables"),
            "headers": dict(headers or {}),
            "timeout": timeout,
        }
        self.calls.append(call)
        return self.handler(call)


def make_scene(
    scene_id: str,
    updated: str,
    performer_ids: list[str] | None = None,
    studio_id: str = "studio-1",
    tag_ids: list[str] | None = None,
    title: str | None = None,
) -> dict:
    return {
        "id": scene_id,
        "title": title or f"Scene {scene_id}",
        "details": "Details",
        "release_date": "2024-01-15",
        "updated": updated,
        "urls": [{"url": f"https://example.com/{scene_id}", "site": {"name": "Site", "url": ""}}],
        "studio": {"id": studio_id, "name": f"Studio {studio_id}", "parent": None},
        "images": [{"id": f"img-{scene_id}", "url": f"https://img/{scene_id}.jpg"}],
        "performers": [
            {"performer": {"id": pid, "name": f"Performer {pid}", "images": []}}
            for pid in (performer_ids or [])
        ],
        "duration": 1800,
        "code": scene_id.upper(),
        "tags": [{"id": tid, "name": f"Tag {tid}"} for tid in (tag_ids or [])],
    }


class TestConstants(unittest.TestCase):
    def test_pagination_constants(self) -> None:
        self.assertEqual(constants.SCENES_PER_PAGE, 25)
        self.assertEqual(constants.PERFORMERS_PER_PAGE, 100)
        self.assertEqual(constants.LOCAL_SCENES_PER_PAGE, 100)
        self.assertEqual(constants.LOCAL_STUDIOS_PER_PAGE, 100)
        self.assertEqual(constants.STASHDB_SCENES_PER_PAGE, 100)
        self.assertEqual(constants.STASHDB_TAGS_PER_PAGE, 100)
        self.assertEqual(constants.STASHDB_MULTI_ID_CHUNK_SIZE, 20)
        self.assertEqual(constants.STASHDB_MAX_REQUESTS_PER_MINUTE, 60)


class TestRateLimiter(unittest.TestCase):
    def test_burst_then_sleep_exact_window(self) -> None:
        clock = FakeClock(initial=100.0)
        limiter = SlidingWindowRateLimiter(
            max_requests=60,
            window_seconds=60.0,
            clock=clock.monotonic,
            sleeper=clock.sleep,
        )

        for _ in range(60):
            limiter.acquire()
        self.assertEqual(clock.sleeps, [])

        clock.now = 110.0
        limiter.acquire()
        self.assertEqual(clock.sleeps, [50.0])
        self.assertEqual(clock.now, 160.0)

    def test_window_slides_as_time_advances(self) -> None:
        clock = FakeClock(initial=0.0)
        limiter = SlidingWindowRateLimiter(
            max_requests=2,
            window_seconds=10.0,
            clock=clock.monotonic,
            sleeper=clock.sleep,
        )

        limiter.acquire()
        clock.now = 4.0
        limiter.acquire()
        clock.now = 6.0
        limiter.acquire()  # oldest was at 0.0 -> sleeps 4.0s until 10.0
        self.assertEqual(clock.sleeps, [4.0])
        self.assertEqual(clock.now, 10.0)

        clock.now = 14.0  # slot at 4.0 has expired
        limiter.acquire()
        self.assertEqual(clock.sleeps, [4.0])

    def test_disabled_when_non_positive(self) -> None:
        clock = FakeClock(initial=0.0)
        limiter = SlidingWindowRateLimiter(
            max_requests=0,
            window_seconds=60.0,
            clock=clock.monotonic,
            sleeper=clock.sleep,
        )
        for _ in range(100):
            limiter.acquire()
        self.assertEqual(clock.sleeps, [])

    def test_on_wait_callback_invoked_only_when_throttled(self) -> None:
        clock = FakeClock(initial=50.0)
        waits: list[float] = []
        limiter = SlidingWindowRateLimiter(
            max_requests=2,
            window_seconds=10.0,
            clock=clock.monotonic,
            sleeper=clock.sleep,
            on_wait=waits.append,
        )

        limiter.acquire()
        limiter.acquire()
        self.assertEqual(waits, [])

        clock.now = 53.0
        limiter.acquire()
        self.assertEqual(waits, [7.0])


class TestStashDbClientHttpAndPagination(unittest.TestCase):
    def test_headers_timeout_and_retry_on_429_and_503(self) -> None:
        clock = FakeClock()
        limiter = SlidingWindowRateLimiter(
            max_requests=60,
            window_seconds=60.0,
            clock=clock.monotonic,
            sleeper=clock.sleep,
        )
        responses = iter(
            [
                FakeResponse(status_code=429, headers={"Retry-After": "12"}),
                FakeResponse(status_code=503, text="Service Unavailable"),
                FakeResponse(
                    status_code=200,
                    json_data={"data": {"findPerformer": {"images": [{"url": "https://img/p.jpg"}]}}},
                ),
            ]
        )
        session = FakeSession(lambda _call: next(responses))
        client = StashDbClient(
            "https://stashdb.org/graphql",
            "secret-key",
            rate_limiter=limiter,
            session=session,
            wall_clock=clock.time,
            sleeper=clock.sleep,
        )

        url = client.query_performer_image("perf-1")
        self.assertEqual(url, "https://img/p.jpg")
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(len(limiter._timestamps), 3)
        self.assertEqual(clock.sleeps, [12.0, 2.0])
        self.assertEqual(session.calls[0]["headers"]["User-Agent"], constants.USER_AGENT)
        self.assertEqual(session.calls[0]["headers"]["Apikey"], "secret-key")
        self.assertEqual(session.calls[0]["timeout"], constants.REQUEST_TIMEOUT_SECONDS)

    def test_non_retryable_400_and_graphql_errors(self) -> None:
        clock = FakeClock()
        session_400 = FakeSession(lambda _c: FakeResponse(status_code=400, text="Bad Request"))
        client_400 = StashDbClient(
            "https://stashdb.org/graphql",
            "key",
            session=session_400,
            wall_clock=clock.time,
            sleeper=clock.sleep,
        )
        self.assertIsNone(client_400.query_performer_image("perf-1"))
        self.assertEqual(len(session_400.calls), 1)
        self.assertEqual(clock.sleeps, [])

        session_gql_err = FakeSession(
            lambda _c: FakeResponse(status_code=200, json_data={"errors": [{"message": "boom"}], "data": None})
        )
        client_gql_err = StashDbClient(
            "https://stashdb.org/graphql",
            "key",
            session=session_gql_err,
            wall_clock=clock.time,
            sleeper=clock.sleep,
        )
        self.assertIsNone(client_gql_err._gql_query("{ test }"))

    def test_pagination_handles_clamped_pages_and_empty_page(self) -> None:
        def handler(call: dict) -> FakeResponse:
            page = call["variables"]["input"]["page"]
            self.assertEqual(call["variables"]["input"]["per_page"], 100)
            if page == 1:
                # Server clamped to 2 even though per_page=100, count=3
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 3,
                                "scenes": [
                                    make_scene("s1", "2026-12-10T10:00:00Z", ["p1"]),
                                    make_scene("s2", "2026-12-09T10:00:00Z", ["p1"]),
                                ],
                            }
                        }
                    }
                )
            if page == 2:
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 3,
                                "scenes": [
                                    make_scene("s3", "2026-12-08T10:00:00Z", ["p1"]),
                                ],
                            }
                        }
                    }
                )
            return FakeResponse(json_data={"data": {"queryScenes": {"count": 3, "scenes": []}}})

        session = FakeSession(handler)
        client = StashDbClient("https://stashdb.org/graphql", "key", session=session)
        scenes = client.query_scenes("p1")
        self.assertEqual([s["id"] for s in scenes], ["s1", "s2", "s3"])
        self.assertEqual(len(session.calls), 2)

        # Also stop cleanly on empty page if count > returned scenes
        empty_session = FakeSession(
            lambda _c: FakeResponse(json_data={"data": {"queryScenes": {"count": 10, "scenes": []}}})
        )
        empty_client = StashDbClient("https://stashdb.org/graphql", "key", session=empty_session)
        self.assertEqual(empty_client.query_scenes("p1"), [])
        self.assertEqual(len(empty_session.calls), 1)

    def test_multi_id_chunking_45_performers(self) -> None:
        performer_ids = [f"p-{i}" for i in range(45)]
        chunk_sizes: list[int] = []

        def handler(call: dict) -> FakeResponse:
            chunk = call["variables"]["input"]["performers"]["value"]
            chunk_sizes.append(len(chunk))
            return FakeResponse(
                json_data={
                    "data": {
                        "queryScenes": {
                            "count": len(chunk),
                            "scenes": [
                                make_scene(f"sc-{pid}", "2026-12-10T00:00:00Z", [pid])
                                for pid in chunk
                            ],
                        }
                    }
                }
            )

        session = FakeSession(handler)
        client = StashDbClient("https://stashdb.org/graphql", "key", session=session)
        result = client.query_scenes_by_performers(performer_ids)

        self.assertEqual(chunk_sizes, [20, 20, 5])
        self.assertEqual(len(result), 45)
        self.assertEqual(result["p-0"][0]["id"], "sc-p-0")
        self.assertEqual(result["p-44"][0]["id"], "sc-p-44")


class TestStashboxCacheAndIncrementalSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "stashbox_cache.sqlite"
        self.cache = StashboxCache(self.db_path)
        self.clock = FakeClock(initial=1_700_000_000.0)
        self.endpoint = "https://stashdb.org/graphql"

    def tearDown(self) -> None:
        self.cache.close()
        self.tmpdir.cleanup()

    def _make_client(self, handler) -> tuple[StashDbClient, FakeSession]:
        session = FakeSession(handler)
        client = StashDbClient(
            self.endpoint,
            "api-key",
            cache=self.cache,
            rate_limiter=SlidingWindowRateLimiter(max_requests=0),
            session=session,
            wall_clock=self.clock.time,
            sleeper=self.clock.sleep,
        )
        return client, session

    def test_cooldown_global_optimistic_hit_miss_and_6h_window(self) -> None:
        phase = "initial"

        def handler(call: dict) -> FakeResponse:
            qinput = call["variables"]["input"]
            if phase == "initial":
                if "performers" in qinput:
                    return FakeResponse(
                        json_data={
                            "data": {
                                "queryScenes": {
                                    "count": 2,
                                    "scenes": [
                                        make_scene(
                                            "s1",
                                            "2026-12-13T10:00:00.500Z",
                                            performer_ids=["p1"],
                                            studio_id="st1",
                                            tag_ids=["t1"],
                                        ),
                                        make_scene(
                                            "s2",
                                            "2026-12-13T09:00:00Z",
                                            performer_ids=["p2"],
                                            studio_id="st2",
                                            tag_ids=["t2"],
                                        ),
                                    ],
                                }
                            }
                        }
                    )
            elif phase == "global_hit":
                # Unfiltered global page covering watermark 2026-12-13T10:00:00.500Z
                self.assertNotIn("performers", qinput)
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 5000,
                                "scenes": [
                                    # New scene for p1
                                    make_scene(
                                        "s3",
                                        "2026-12-13T11:30:00Z",
                                        performer_ids=["p1"],
                                        studio_id="st1",
                                    ),
                                    # Unrelated scene should be ignored
                                    make_scene(
                                        "s_unrelated",
                                        "2026-12-13T11:15:00Z",
                                        performer_ids=["p_other"],
                                        studio_id="st_other",
                                    ),
                                    # Edited existing scene s2: p2 removed, p1 added
                                    make_scene(
                                        "s2",
                                        "2026-12-13T11:00:00Z",
                                        performer_ids=["p1"],
                                        studio_id="st2",
                                        tag_ids=["t2"],
                                    ),
                                    # Oldest scene on page <= 2026-12-13T10:00:00.500Z
                                    make_scene(
                                        "s_old",
                                        "2026-12-13T10:00:00Z",
                                        performer_ids=["p_other"],
                                        studio_id="st_other",
                                    ),
                                ],
                            }
                        }
                    }
                )
            elif phase == "global_miss_fallback":
                if "performers" not in qinput:
                    # Global page does NOT reach back to 11:30:00Z
                    return FakeResponse(
                        json_data={
                            "data": {
                                "queryScenes": {
                                    "count": 5000,
                                    "scenes": [
                                        make_scene(
                                            "s_global_new",
                                            "2026-12-13T14:00:00Z",
                                            performer_ids=["p_other"],
                                        ),
                                        make_scene(
                                            "s_global_older",
                                            "2026-12-13T12:00:00Z",
                                            performer_ids=["p_other"],
                                        ),
                                    ],
                                }
                            }
                        }
                    )
                page = qinput["page"]
                if page == 1:
                    return FakeResponse(
                        json_data={
                            "data": {
                                "queryScenes": {
                                    "count": 3,
                                    "scenes": [
                                        make_scene(
                                            "s4",
                                            "2026-12-13T13:00:00Z",
                                            performer_ids=["p2"],
                                        ),
                                        # Fractional seconds vs Z watermark test: 11:30:00Z == watermark
                                        make_scene(
                                            "s3",
                                            "2026-12-13T11:30:00Z",
                                            performer_ids=["p1"],
                                            studio_id="st1",
                                        ),
                                    ],
                                }
                            }
                        }
                    )
                # Page 2 has scene older than watermark -> stops pagination
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 3,
                                "scenes": [
                                    make_scene(
                                        "s1",
                                        "2026-12-13T10:00:00.500Z",
                                        performer_ids=["p1"],
                                    )
                                ],
                            }
                        }
                    }
                )
            elif phase == "after_6h":
                # Should skip global check and include performers filter directly
                self.assertIn("performers", qinput)
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 1,
                                "scenes": [
                                    make_scene(
                                        "s5",
                                        "2026-12-13T23:00:00Z",
                                        performer_ids=["p1"],
                                    )
                                ],
                            }
                        }
                    }
                )
            raise AssertionError(f"Unexpected call in phase {phase}: {qinput}")

        client, session = self._make_client(handler)

        # 1) Initial full sync
        res1 = client.query_scenes_by_performers(["p1", "p2"])
        self.assertEqual(len(session.calls), 1)
        self.assertEqual({s["id"] for s in res1["p1"]}, {"s1"})
        self.assertEqual({s["id"] for s in res1["p2"]}, {"s2"})

        # 2) Within 5-minute cooldown -> 0 HTTP requests
        self.clock.now += 120.0
        res2 = client.query_scenes_by_performers(["p1", "p2"])
        self.assertEqual(len(session.calls), 1)
        self.assertEqual({s["id"] for s in res2["p1"]}, {"s1"})

        # 3) Between 5m and 6h -> 1 global optimistic request hits
        phase = "global_hit"
        self.clock.now += 600.0
        res3 = client.query_scenes_by_performers(["p1", "p2"])
        self.assertEqual(len(session.calls), 2)
        self.assertEqual({s["id"] for s in res3["p1"]}, {"s1", "s2", "s3"})
        self.assertEqual({s["id"] for s in res3["p2"]}, set())
        self.assertEqual(self.cache.get_existing_scene_ids(self.endpoint, ["s_unrelated"]), set())

        # 4) Global miss -> 1 global + filtered incremental stopping at watermark
        phase = "global_miss_fallback"
        self.clock.now += 600.0
        res4 = client.query_scenes_by_performers(["p1", "p2"])
        self.assertEqual(len(session.calls), 5)  # +1 global +2 filtered pages
        self.assertEqual({s["id"] for s in res4["p2"]}, {"s4"})

        # 5) After >6h -> skips global optimistic check and runs filtered incremental directly
        phase = "after_6h"
        self.clock.now += 8 * 3600.0
        res5 = client.query_scenes_by_performers(["p1", "p2"])
        self.assertEqual(len(session.calls), 6)
        self.assertIn("s5", {s["id"] for s in res5["p1"]})

    def test_timestamp_comparison_fractional_vs_z(self) -> None:
        self.assertGreater(
            parse_iso_timestamp("2026-12-13T10:00:00.500Z"),
            parse_iso_timestamp("2026-12-13T10:00:00Z"),
        )
        self.assertEqual(
            parse_iso_timestamp("2026-12-13T10:00:00Z"),
            parse_iso_timestamp("2026-12-13T10:00:00+00:00"),
        )

    def test_partial_coverage_mixed_new_entity_14d_resync_and_zero_scene_entity(self) -> None:
        calls_log: list[dict] = []

        def handler(call: dict) -> FakeResponse:
            qinput = call["variables"]["input"]
            calls_log.append(qinput)
            if "performers" in qinput:
                pids = qinput["performers"]["value"]
                if pids == ["p_zero"]:
                    return FakeResponse(json_data={"data": {"queryScenes": {"count": 0, "scenes": []}}})
                if pids == ["p_new"]:
                    return FakeResponse(
                        json_data={
                            "data": {
                                "queryScenes": {
                                    "count": 1,
                                    "scenes": [make_scene("s_new", "2026-12-13T08:00:00Z", ["p_new"])],
                                }
                            }
                        }
                    )
                if pids == ["p_old"]:
                    # After 14d full resync, s_deleted is gone
                    return FakeResponse(
                        json_data={
                            "data": {
                                "queryScenes": {
                                    "count": 1,
                                    "scenes": [make_scene("s_kept", "2026-12-13T05:00:00Z", ["p_old"])],
                                }
                            }
                        }
                    )
                # Initial query for ["p_old", "p_zero"]
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 2,
                                "scenes": [
                                    make_scene("s_kept", "2026-12-13T05:00:00Z", ["p_old"]),
                                    make_scene("s_deleted", "2026-12-13T04:00:00Z", ["p_old"]),
                                ],
                            }
                        }
                    }
                )
            # Global page: oldest is 06:00:00Z -> covers p_new (08:00? No, 06 <= 08 covers p_new! Wait:
            # p_old watermark is 05:00Z -> NOT covered (06 > 05). p_zero watermark is now-5m (~08:55) -> covered!)
            return FakeResponse(
                json_data={
                    "data": {
                        "queryScenes": {
                            "count": 1000,
                            "scenes": [make_scene("s_g", "2026-12-13T06:00:00Z", ["other"])],
                        }
                    }
                }
            )

        client, _ = self._make_client(handler)
        # Seed p_old + p_zero (0 scenes)
        res = client.query_scenes_by_performers(["p_old", "p_zero"])
        self.assertEqual({s["id"] for s in res["p_old"]}, {"s_kept", "s_deleted"})
        self.assertEqual(res["p_zero"], [])

        # 2m later, add p_new -> only p_new is full-synced; p_old/p_zero stay on cooldown
        self.clock.now += 120.0
        calls_log.clear()
        res2 = client.query_scenes_by_performers(["p_old", "p_zero", "p_new"])
        self.assertEqual(len(calls_log), 1)
        self.assertEqual(calls_log[0]["performers"]["value"], ["p_new"])
        self.assertEqual({s["id"] for s in res2["p_new"]}, {"s_new"})

        # 10m later, global page (oldest 06:00Z) covers p_new (08:00Z), does NOT cover p_old (05:00Z)
        # Note: p_zero fallback watermark is 1700000000 - 300 = ~2023; use explicit watermark via delta/global
        self.clock.now += 600.0
        calls_log.clear()
        client.query_scenes_by_performers(["p_old", "p_new"])
        self.assertEqual(len(calls_log), 2)  # 1 global + 1 filtered for p_old only (p_new covered!)
        self.assertEqual(calls_log[1]["performers"]["value"], ["p_old"])

        # Advance 14 days -> full resync prunes s_deleted + orphan row
        self.clock.now += constants.CACHE_FULL_RESYNC_SECONDS + 10.0
        calls_log.clear()
        res_resync = client.query_scenes_by_performers(["p_old"])
        self.assertEqual({s["id"] for s in res_resync["p_old"]}, {"s_kept"})
        self.assertEqual(self.cache.get_existing_scene_ids(self.endpoint, ["s_deleted"]), set())

    def test_cross_entity_global_update_and_metadata_cache(self) -> None:
        studio_img_calls = 0
        tag_calls = 0
        children_calls = 0

        def handler(call: dict) -> FakeResponse:
            nonlocal studio_img_calls, tag_calls, children_calls
            query = call["query"]
            if "FindStudio" in query and "images" in query:
                studio_img_calls += 1
                return FakeResponse(
                    json_data={"data": {"findStudio": {"images": [{"url": "https://img/st1.png"}]}}}
                )
            if "FindStudio" in query and "child_studios" in query:
                children_calls += 1
                return FakeResponse(
                    json_data={"data": {"findStudio": {"child_studios": [{"id": "st-child", "name": "Child"}]}}}
                )
            if "QueryTags" in query:
                tag_calls += 1
                qinput = call["variables"]["input"]
                self.assertEqual(qinput["per_page"], 100)
                for forbidden in ("name", "names", "text"):
                    self.assertNotIn(forbidden, qinput)
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryTags": {
                                "count": 1,
                                "tags": [
                                    {
                                        "id": "tag-1",
                                        "name": "POV",
                                        "aliases": [],
                                        "updated": "2026-12-13T10:00:00Z",
                                    }
                                ],
                            }
                        }
                    }
                )
            qinput = call["variables"]["input"]
            if "studios" in qinput:
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryScenes": {
                                "count": 1,
                                "scenes": [make_scene("s1", "2026-12-13T10:00:00Z", studio_id="st1")],
                            }
                        }
                    }
                )
            # Global query covering studio st1
            return FakeResponse(
                json_data={
                    "data": {
                        "queryScenes": {
                            "count": 1,
                            "scenes": [make_scene("s1", "2026-12-13T10:00:00Z", studio_id="st1")],
                        }
                    }
                }
            )

        client, session = self._make_client(handler)

        # Metadata caching (hit within 7d, expire after 7d)
        self.assertEqual(client.query_studio_image("st1"), "https://img/st1.png")
        self.assertEqual(client.query_studio_image("st1"), "https://img/st1.png")
        self.assertEqual(studio_img_calls, 1)

        self.assertEqual(client.find_tag_id("pov"), "tag-1")
        self.assertEqual(client.find_tag_id("POV"), "tag-1")
        self.assertEqual(tag_calls, 1)

        self.assertEqual(client.find_studio_children("st-parent"), [{"id": "st-child", "name": "Child"}])
        self.assertEqual(client.find_studio_children("st-parent"), [{"id": "st-child", "name": "Child"}])
        self.assertEqual(children_calls, 1)

        # After 7 days -> re-queries metadata
        self.clock.now += constants.CACHE_METADATA_TTL_SECONDS + 1
        client.find_tag_id("POV")
        self.assertEqual(tag_calls, 2)

        # Cross-entity global update: seed studio st1, advance 10m, run performer global check
        client.query_scenes_by_studio(["st1"])
        self.clock.now += 600.0
        # Trigger global update via tag or another delta entity? Perform query_scenes_by_studio again
        # or add another studio? Let's test via clear() wiping everything
        calls_before = len(session.calls)
        client.query_scenes_by_studio(["st1"])  # global check (1 call) updates st1
        self.assertEqual(len(session.calls), calls_before + 1)
        client.query_scenes_by_studio(["st1"])  # within 5m cooldown -> 0 calls
        self.assertEqual(len(session.calls), calls_before + 1)

        # Error does NOT get cached for metadata
        err_client, _ = self._make_client(lambda _c: FakeResponse(status_code=500, text="err"))
        self.assertIsNone(err_client.find_tag_id("MissingOrError"))
        self.assertIsNone(err_client.query_studio_image("st-err"))
        self.assertEqual(err_client.find_studio_children("st-err-parent"), [])

        # Invalidate cached studio_children metadata on scene query GraphQL error
        self.cache.set_metadata(
            self.endpoint,
            "studio_children",
            "st-parent",
            [{"id": "st-child", "name": "Child"}],
            self.clock.now,
        )
        err_client.query_scenes_by_studio(["st-child"])
        hit, _ = self.cache.get_metadata(
            self.endpoint,
            "studio_children",
            "st-parent",
            constants.CACHE_METADATA_TTL_SECONDS,
            self.clock.now,
        )
        self.assertFalse(hit)

        # Clear wipes all tables
        self.cache.clear()
        self.assertEqual(self.cache.get_entity_sync_states(self.endpoint, "studio", ["st1"]), {})


class TestCompleterAndLocalStashIntegration(unittest.TestCase):
    def test_process_performers_batches_once(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.query_scenes_by_performers.return_value = {"p1-sid": [], "p2-sid": []}

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "1"}
        local_stash.find_performers.return_value = [
            {"id": 1, "name": "Perf 1", "tags": [], "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]},
            {"id": 2, "name": "Perf 2", "tags": [], "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}]},
        ]
        local_stash.find_scenes_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.find_performers_by_stash_ids.return_value = [
            {"id": 10, "stash_ids": [{"endpoint": "ep", "stash_id": "p1-sid"}]},
            {"id": 20, "stash_ids": [{"endpoint": "ep", "stash_id": "p2-sid"}]},
        ]
        missing_stash.find_scenes_paginated.return_value = []

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_performers()

        stashbox.query_scenes_by_performers.assert_called_once_with(["p1-sid", "p2-sid"])
        stashbox.query_scenes.assert_not_called()

    def test_process_tags_uses_local_stash_id_and_falls_back(self) -> None:
        stashbox = MagicMock(spec=StashboxClient)
        stashbox.find_tag_id.return_value = "t2-resolved"
        stashbox.query_scenes_by_tags.return_value = []

        local_stash = MagicMock()
        local_stash.find_tag.return_value = {"id": "parent-1"}
        local_stash.find_child_tags.return_value = [
            {
                "id": "10",
                "name": "MatchedTag",
                "stash_ids": [{"endpoint": "ep", "stash_id": "t1-local"}],
            },
            {
                "id": "11",
                "name": "UnmatchedTag",
                "stash_ids": [],
            },
        ]
        local_stash.find_all_scenes.return_value = []
        local_stash.find_scenes_paginated.return_value = []

        missing_stash = MagicMock()
        missing_stash.find_all_scenes.return_value = []
        missing_stash.find_scenes_paginated.return_value = []

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            MagicMock(),
            stashbox,
            local_stash,
            missing_stash,
        )
        completer.process_tags()

        stashbox.find_tag_id.assert_called_once_with("UnmatchedTag")
        stashbox.query_scenes_by_tags.assert_called_once_with(
            [("t1-local", "MatchedTag"), ("t2-resolved", "UnmatchedTag")]
        )

    def test_local_stash_find_child_tags_fallback(self) -> None:
        client = LocalStashClient({"scheme": "http", "host": "localhost", "port": 9999}, MagicMock())
        mock_iface = MagicMock()
        mock_iface.find_tags.side_effect = [Exception("Unknown field stash_ids"), [{"id": 1, "name": "T"}]]
        client.local_stash = mock_iface

        tags = client.find_child_tags("parent-1")
        self.assertEqual(tags, [{"id": 1, "name": "T"}])
        self.assertEqual(mock_iface.find_tags.call_count, 2)

    def test_stashbox_client_default_batch_delegation(self) -> None:
        class DummyClient(StashboxClient):
            def query_performer_image(self, performer_stash_id):
                return None

            def query_studio_image(self, studio_stash_id):
                return None

            def query_scenes(self, performer_stash_id):
                return [{"id": f"scene-{performer_stash_id}"}]

            def query_scenes_by_studio(self, studio_stash_ids):
                return []

            def query_scenes_by_tag(self, tag_id, tag_name=None):
                return [{"id": f"tag-scene-{tag_id}"}]

            def find_studio_children(self, studio_stash_id):
                return []

            def find_tag_id(self, tag_name):
                return None

        dummy = DummyClient()
        self.assertEqual(
            dummy.query_scenes_by_performers(["p1", "p2"]),
            {"p1": [{"id": "scene-p1"}], "p2": [{"id": "scene-p2"}]},
        )
        self.assertEqual(
            dummy.query_scenes_by_tags([("t1", "Tag1"), ("t2", "Tag2")]),
            [{"id": "tag-scene-t1"}, {"id": "tag-scene-t2"}],
        )

    def test_clear_cache_task_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "stashbox_cache.sqlite"
            with StashboxCache(cache_path) as cache:
                cache.set_metadata("https://stashdb.org/graphql", "tag_id", "k", "v", 100.0)

            with (
                patch.object(
                    CompleteTheStash,
                    "get_json_input",
                    return_value={"args": {"mode": "clear_cache"}, "server_connection": {}},
                ),
                patch.object(CompleteTheStash, "get_default_cache_path", return_value=cache_path),
                patch.object(CompleteTheStash, "LocalStashClient") as local_cls,
            ):
                CompleteTheStash.execute()
                local_cls.assert_not_called()

            with StashboxCache(cache_path) as cache:
                hit, _ = cache.get_metadata("https://stashdb.org/graphql", "tag_id", "k", 999999.0, 100.0)
                self.assertFalse(hit)


class TestProgressAndDebugLogging(unittest.TestCase):
    def test_stashdb_client_logs_debug_pages_periodic_info_and_rate_limit_wait(self) -> None:
        import StashDbClient as stashdb_mod

        clock = FakeClock(initial=1_700_000_000.0)

        def handler(call: dict) -> FakeResponse:
            page = call["variables"]["input"]["page"]
            if page > 1:
                clock.now += constants.PROGRESS_LOG_INTERVAL_SECONDS + 1.0
            return FakeResponse(
                json_data={
                    "data": {
                        "queryScenes": {
                            "count": 3,
                            "scenes": [make_scene(f"s{page}", "2026-12-13T10:00:00Z", studio_id="st1")],
                        }
                    }
                }
            )

        session = FakeSession(handler)
        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
            fake_logger = MagicMock()
            with patch.object(stashdb_mod, "logger", fake_logger):
                client = StashDbClient(
                    "https://stashdb.org/graphql",
                    "key",
                    cache=cache,
                    session=session,
                    wall_clock=clock.time,
                    sleeper=clock.sleep,
                )
                # Replace default limiter's clock/sleeper while keeping its on_wait logger callback
                client._rate_limiter.max_requests = 2
                client._rate_limiter._clock = clock.monotonic
                client._rate_limiter._sleeper = clock.sleep

                client.query_scenes_by_studio(["st1"])

            info_msgs = [call.args[0] for call in fake_logger.info.call_args_list]
            debug_msgs = [call.args[0] for call in fake_logger.debug.call_args_list]

            self.assertTrue(any("StashDB studio sync:" in m for m in info_msgs))
            self.assertTrue(any("Loading cached scenes for 1 studio(s) from local SQLite cache..." in m for m in info_msgs))
            self.assertTrue(any("fetched so far..." in m for m in info_msgs))
            self.assertTrue(any("StashDB rate limit reached" in m for m in info_msgs))
            self.assertTrue(any("page 1 returned 1 scene(s)" in m for m in debug_msgs))
            self.assertTrue(any("page 2 returned 1 scene(s)" in m for m in debug_msgs))

    def test_completer_logs_periodic_info_during_long_loops(self) -> None:
        clock = FakeClock(initial=100.0)
        fake_logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        missing_stash = MagicMock()

        def slow_create_performer(_data):
            clock.now += constants.PROGRESS_LOG_INTERVAL_SECONDS + 1.0
            return {"id": 10}

        def slow_find_scenes(_sid):
            clock.now += constants.PROGRESS_LOG_INTERVAL_SECONDS + 1.0
            return [{"id": 99}]

        def slow_local_pages(page, per_page):
            clock.now += constants.PROGRESS_LOG_INTERVAL_SECONDS + 1.0
            if page == 1:
                return [{"id": 1, "stash_ids": [{"endpoint": "ep", "stash_id": "sc1"}]}] * per_page
            return []

        def slow_missing_pages(page, per_page):
            clock.now += constants.PROGRESS_LOG_INTERVAL_SECONDS + 1.0
            if page == 1:
                return [{"id": 2, "title": "Dup", "stash_ids": [{"endpoint": "ep", "stash_id": "sc1"}]}] * per_page
            return []

        missing_stash.find_performers_by_stash_ids.return_value = []
        missing_stash.create_performer.side_effect = slow_create_performer
        missing_stash.find_scenes_by_stash_id.side_effect = slow_find_scenes
        local_stash.find_scenes_paginated.side_effect = slow_local_pages
        local_stash.find_scenes_by_stash_ids.return_value = [
            {"id": 1, "stash_ids": [{"endpoint": "ep", "stash_id": "sc1"}]}
        ]
        missing_stash.find_scenes_paginated.side_effect = slow_missing_pages

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            fake_logger,
            stashbox,
            local_stash,
            missing_stash,
            clock=clock.monotonic,
        )

        scenes = [
            make_scene("sc1", "2026-12-13T10:00:00Z", performer_ids=["p1"]),
            make_scene("sc2", "2026-12-13T10:00:00Z", performer_ids=["p2"]),
        ]
        completer._ensure_performers_for_scenes(scenes)
        completer._create_missing_scenes(scenes, {"p1": 10, "p2": 10})
        completer._cleanup_duplicate_missing_scenes()

        info_msgs = [call.args[0] for call in fake_logger.info.call_args_list]
        debug_msgs = [call.args[0] for call in fake_logger.debug.call_args_list]

        self.assertTrue(any("Ensuring 2 unique performer(s) exist" in m for m in info_msgs))
        self.assertTrue(any("Ensuring performers in missing Stash: 1/2 checked" in m for m in info_msgs))
        self.assertTrue(any("Creating up to 2 missing scene(s)..." in m for m in info_msgs))
        self.assertTrue(any("Creating missing scenes: 1/2 processed" in m for m in info_msgs))
        self.assertTrue(any("Cleaning up duplicate scenes from missing Stash" in m for m in info_msgs))
        self.assertTrue(any("Cleanup: checking missing Stash scenes" in m for m in info_msgs))
        self.assertTrue(any("Duplicate cleanup complete:" in m for m in info_msgs))
        self.assertTrue(any("Creating missing performer 1/2:" in m for m in debug_msgs))
        self.assertTrue(any("Processing missing scene 1/2:" in m for m in debug_msgs))

    def test_v1_to_v2_non_destructive_migration_and_covering_index_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy_v1.sqlite"
            scene = make_scene("s-v1", "2026-12-13T10:00:00Z", performer_ids=["p1"], studio_id="st1")

            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE scenes (
                    endpoint TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    PRIMARY KEY (endpoint, scene_id)
                );
                CREATE TABLE scene_entities (
                    endpoint TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    PRIMARY KEY (endpoint, entity_type, entity_id, scene_id)
                );
                CREATE INDEX idx_scene_entities_lookup ON scene_entities (endpoint, entity_type, entity_id);
                CREATE INDEX idx_scene_entities_scene ON scene_entities (endpoint, scene_id);
                CREATE TABLE entity_sync (
                    endpoint TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    synced_up_to TEXT NOT NULL,
                    checked_at REAL NOT NULL,
                    full_synced_at REAL NOT NULL,
                    PRIMARY KEY (endpoint, entity_type, entity_id)
                );
                CREATE TABLE metadata_cache (
                    endpoint TEXT NOT NULL,
                    category TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    cached_at REAL NOT NULL,
                    PRIMARY KEY (endpoint, category, cache_key)
                );
                PRAGMA user_version = 1;
                """
            )
            conn.execute(
                "INSERT INTO scenes VALUES (?, ?, ?, ?)",
                ("https://stashdb.org/graphql", "s-v1", "2026-12-13T10:00:00Z", json.dumps(scene)),
            )
            conn.execute(
                "INSERT INTO scene_entities VALUES (?, ?, ?, ?)",
                ("https://stashdb.org/graphql", "studio", "st1", "s-v1"),
            )
            conn.execute(
                "INSERT INTO entity_sync VALUES (?, ?, ?, ?, ?, ?)",
                ("https://stashdb.org/graphql", "studio", "st1", "2026-12-13T10:00:00Z", 100.0, 100.0),
            )
            conn.commit()
            conn.close()

            with StashboxCache(db_path) as cache:
                version = cache._conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, 4)

                indexes = {
                    row[0]
                    for row in cache._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    ).fetchall()
                }
                self.assertIn("idx_scene_entities_scene_cov", indexes)
                self.assertNotIn("idx_scene_entities_scene", indexes)
                self.assertNotIn("idx_scene_entities_lookup", indexes)

                scenes = cache.get_scenes_for_entities("https://stashdb.org/graphql", "studio", ["st1"])
                self.assertEqual([s["id"] for s in scenes["st1"]], ["s-v1"])
                states = cache.get_entity_sync_states("https://stashdb.org/graphql", "studio", ["st1"])
                self.assertIn("st1", states)

                plan_rows = cache._conn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    DELETE FROM scenes
                    WHERE endpoint = ?
                      AND scene_id IN (?)
                      AND NOT EXISTS (
                          SELECT 1
                          FROM scene_entities se
                          JOIN entity_sync es
                            ON es.endpoint = se.endpoint
                           AND es.entity_type = se.entity_type
                           AND es.entity_id = se.entity_id
                          WHERE se.endpoint = scenes.endpoint
                            AND se.scene_id = scenes.scene_id
                      )
                    """,
                    ("https://stashdb.org/graphql", "s-v1"),
                ).fetchall()
                plan_details = " | ".join(row["detail"] for row in plan_rows)
                self.assertIn("idx_scene_entities_scene_cov", plan_details)
                self.assertIn("endpoint=? AND scene_id=?", plan_details)

    def test_v2_to_v3_migration_pragmas_pk_lookup_and_skip_unchanged_scenes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "legacy_v2.sqlite"
            ep = "https://stashdb.org/graphql"
            scene_v2 = make_scene("s-v2", "2026-12-13T10:00:00Z", performer_ids=["p1"], studio_id="st1")

            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE scenes (
                    endpoint TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    PRIMARY KEY (endpoint, scene_id)
                );
                CREATE TABLE scene_entities (
                    endpoint TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    PRIMARY KEY (endpoint, entity_type, entity_id, scene_id)
                );
                CREATE INDEX idx_scene_entities_lookup ON scene_entities (endpoint, entity_type, entity_id);
                CREATE INDEX idx_scene_entities_scene_cov ON scene_entities (endpoint, scene_id, entity_type, entity_id);
                CREATE TABLE entity_sync (
                    endpoint TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    synced_up_to TEXT NOT NULL,
                    checked_at REAL NOT NULL,
                    full_synced_at REAL NOT NULL,
                    PRIMARY KEY (endpoint, entity_type, entity_id)
                );
                CREATE TABLE metadata_cache (
                    endpoint TEXT NOT NULL,
                    category TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    cached_at REAL NOT NULL,
                    PRIMARY KEY (endpoint, category, cache_key)
                );
                PRAGMA user_version = 2;
                """
            )
            conn.execute(
                "INSERT INTO scenes VALUES (?, ?, ?, ?)",
                (ep, "s-v2", "2026-12-13T10:00:00Z", json.dumps(scene_v2)),
            )
            conn.execute(
                "INSERT INTO scene_entities VALUES (?, ?, ?, ?)",
                (ep, "studio", "st1", "s-v2"),
            )
            conn.execute(
                "INSERT INTO entity_sync VALUES (?, ?, ?, ?, ?, ?)",
                (ep, "studio", "st1", "2026-12-13T10:00:00Z", 100.0, 100.0),
            )
            conn.execute(
                "INSERT INTO metadata_cache VALUES (?, ?, ?, ?, ?)",
                (ep, "tag_id", "test", json.dumps("t-1"), 100.0),
            )
            conn.commit()
            conn.close()

            with StashboxCache(db_path) as cache:
                self.assertEqual(cache._conn.execute("PRAGMA user_version").fetchone()[0], 4)
                indexes = {
                    row[0]
                    for row in cache._conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    ).fetchall()
                }
                self.assertNotIn("idx_scene_entities_lookup", indexes)
                self.assertIn("idx_scene_entities_scene_cov", indexes)

                # WAL pragmas verified
                self.assertEqual(cache._conn.execute("PRAGMA synchronous").fetchone()[0], 1)
                self.assertEqual(cache._conn.execute("PRAGMA cache_size").fetchone()[0], -32000)
                self.assertEqual(cache._conn.execute("PRAGMA temp_store").fetchone()[0], 2)

                # Legacy v2 data preserved non-destructively
                self.assertEqual(
                    [s["id"] for s in cache.get_scenes_for_entities(ep, "studio", ["st1"])["st1"]],
                    ["s-v2"],
                )
                hit, meta_val = cache.get_metadata(ep, "tag_id", "test", 99999.0, 100.0)
                self.assertTrue(hit)
                self.assertEqual(meta_val, "t-1")

                # PK-based lookup (without DISTINCT) avoids full-endpoint scan
                pk_plan_rows = cache._conn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT entity_id, scene_id
                    FROM scene_entities
                    WHERE endpoint = ? AND entity_type = ? AND entity_id IN (?)
                    """,
                    (ep, "performer", "p1"),
                ).fetchall()
                pk_plan = " | ".join(row["detail"] for row in pk_plan_rows)
                self.assertIn("sqlite_autoindex_scene_entities_1", pk_plan)
                self.assertIn("endpoint=? AND entity_type=? AND entity_id=?", pk_plan)

                # Skip unchanged scenes + self-heal missing entity link + update changed + prune removed
                # 1) Legacy s-v2 is missing ('performer', 'p1', 's-v2') link, and sentinel proves unchanged data_json isn't rewritten
                with cache._conn:
                    sentinel_json = json.dumps({**scene_v2, "_sentinel": "untouched"})
                    cache._conn.execute(
                        "UPDATE scenes SET data_json = ? WHERE endpoint = ? AND scene_id = ?",
                        (sentinel_json, ep, "s-v2"),
                    )
                scene_changed = make_scene("s-chg", "2026-12-13T11:00:00Z", performer_ids=["p1"], studio_id="st1")
                cache.replace_entities_scenes(
                    ep, "performer", ["p1"], [scene_v2, scene_changed], "2026-12-13T11:00:00Z", 200.0
                )
                p1_scenes = {s["id"]: s for s in cache.get_scenes_for_entities(ep, "performer", ["p1"])["p1"]}
                self.assertEqual(set(p1_scenes.keys()), {"s-v2", "s-chg"})
                self.assertEqual(p1_scenes["s-v2"].get("_sentinel"), "untouched")

                # 2) Bumping updated_at rewrites scene_changed; removing s-v2 prunes it
                scene_changed_v2 = make_scene(
                    "s-chg", "2026-12-13T12:00:00Z", performer_ids=["p1"], studio_id="st2"
                )
                scene_changed_v2["title"] = "Updated Title"
                cache.replace_entities_scenes(
                    ep, "performer", ["p1"], [scene_changed_v2], "2026-12-13T12:00:00Z", 300.0
                )
                p1_scenes_after = cache.get_scenes_for_entities(ep, "performer", ["p1"])["p1"]
                self.assertEqual([s["id"] for s in p1_scenes_after], ["s-chg"])
                self.assertEqual(p1_scenes_after[0]["title"], "Updated Title")
                # s-v2 still belongs to st1 (which is in entity_sync) so st1 link stays intact,
                # while p1 link to s-v2 was removed
                self.assertEqual(
                    [s["id"] for s in cache.get_scenes_for_entities(ep, "studio", ["st1"])["st1"]],
                    ["s-v2"],
                )

    def test_get_scenes_for_entities_two_step_indexed_and_sequential_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, StashboxCache(Path(tmpdir) / "c.sqlite") as cache:
            ep1 = "https://ep1.example/graphql"
            ep2 = "https://ep2.example/graphql"

            plan_rows = cache._conn.execute(
                "EXPLAIN QUERY PLAN SELECT scene_id, data_json FROM scenes WHERE +endpoint = ?",
                (ep1,),
            ).fetchall()
            plan_text = " | ".join(row["detail"] for row in plan_rows)
            self.assertIn("SCAN scenes", plan_text)
            self.assertNotIn("USING INDEX", plan_text)

            # Seed 25 scenes on ep1: p1 and p2 share s-shared; p3..p26 have 1 scene each
            ep1_scenes = [make_scene("s-shared", "2026-01-01T00:00:00Z", performer_ids=["p1", "p2"])]
            for i in range(24):
                ep1_scenes.append(
                    make_scene(f"s-{i}", "2026-01-01T00:00:00Z", performer_ids=[f"p-other-{i}"])
                )
            cache.replace_entities_scenes(
                ep1,
                "performer",
                ["p1", "p2", *[f"p-other-{i}" for i in range(24)]],
                ep1_scenes,
                "2026-01-01T00:00:00Z",
                100.0,
            )
            cache.replace_entities_scenes(
                ep2,
                "performer",
                ["p1"],
                [make_scene("s-ep2-only", "2026-01-01T00:00:00Z", performer_ids=["p1"])],
                "2026-01-01T00:00:00Z",
                100.0,
            )

            # Small fetch (1/25 < 10%) -> indexed lookup; shared scene dict reused across entities
            small_res = cache.get_scenes_for_entities(ep1, "performer", ["p1", "p2"])
            self.assertEqual([s["id"] for s in small_res["p1"]], ["s-shared"])
            self.assertEqual([s["id"] for s in small_res["p2"]], ["s-shared"])
            self.assertIs(small_res["p1"][0], small_res["p2"][0])

            # Seed 1,050 scenes on ep1 -> bulk fetch triggers sequential scan & fires on_progress
            bulk_scenes = [
                make_scene(f"bulk-{i}", "2026-01-02T00:00:00Z", performer_ids=["p-bulk"])
                for i in range(1050)
            ]
            cache.replace_entities_scenes(
                ep1, "performer", ["p-bulk"], bulk_scenes, "2026-01-02T00:00:00Z", 200.0
            )
            progress_events: list[tuple[int, int]] = []
            bulk_res = cache.get_scenes_for_entities(
                ep1,
                "performer",
                ["p-bulk", "p1"],
                on_progress=lambda loaded, total: progress_events.append((loaded, total)),
            )
            self.assertEqual(len(bulk_res["p-bulk"]), 1050)
            self.assertEqual([s["id"] for s in bulk_res["p1"]], ["s-shared"])
            self.assertNotIn("s-ep2-only", {s["id"] for s in bulk_res["p1"]})
            self.assertEqual(progress_events, [(1000, 1051)])

    def test_completer_load_missing_and_local_scene_lookup_logging(self) -> None:
        clock = FakeClock(initial=100.0)
        fake_logger = MagicMock()
        stashbox = MagicMock(spec=StashboxClient)
        local_stash = MagicMock()
        missing_stash = MagicMock()

        missing_stash.find_all_scenes_with_provenance.return_value = [{"id": 1, "stash_ids": []}]

        def slow_local_lookup(_endpoint, _chunk):
            clock.now += constants.PROGRESS_LOG_INTERVAL_SECONDS + 1.0
            return [{"id": 9, "stash_ids": [{"endpoint": "ep", "stash_id": "sc-owned"}]}]

        local_stash.find_scenes_by_stash_ids.side_effect = slow_local_lookup

        completer = StashCompleter(
            {"performerTags": ["Completionist"], "stashboxEndpoint": "ep", "sceneExcludeTags": []},
            fake_logger,
            stashbox,
            local_stash,
            missing_stash,
            clock=clock.monotonic,
        )
        loaded = completer._load_existing_missing_scenes()
        self.assertEqual(len(loaded), 1)
        owned = completer._find_local_scene_stash_ids(["sc-owned", "sc-missing"])
        self.assertEqual(owned, {"sc-owned"})

        info_msgs = [call.args[0] for call in fake_logger.info.call_args_list]
        debug_msgs = [call.args[0] for call in fake_logger.debug.call_args_list]
        self.assertIn("Loading existing scenes from missing Stash...", info_msgs)
        self.assertIn("Loaded 1 existing scene(s) from missing Stash.", info_msgs)
        self.assertTrue(
            any("Checking local Stash for owned scenes: 2/2 candidate(s) checked (1 owned)..." in m for m in info_msgs)
        )
        self.assertTrue(
            any("Checking local Stash scenes: 2/2 candidate(s) checked (1 already owned)." in m for m in debug_msgs)
        )


class TestTagCatalogPrivacyAndSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self.tmpdir.name) / "tag_cache.sqlite"
        self.cache = StashboxCache(self.cache_path)
        self.clock = FakeClock(initial=1_765_000_000.0)  # ~2025-12-06 UTC
        self.endpoint = "https://stashdb.org/graphql"

    def tearDown(self) -> None:
        self.cache.close()
        self.tmpdir.cleanup()

    def _make_client(
        self, handler, use_cache: bool = True
    ) -> tuple[StashDbClient, FakeSession]:
        session = FakeSession(handler)
        limiter = SlidingWindowRateLimiter(
            max_requests=60, window_seconds=60.0, clock=self.clock.monotonic, sleeper=self.clock.sleep
        )
        client = StashDbClient(
            self.endpoint,
            "api-key",
            cache=self.cache if use_cache else None,
            rate_limiter=limiter,
            session=session,
            wall_clock=self.clock.time,
            sleeper=self.clock.sleep,
        )
        return client, session

    def test_full_catalog_pagination_precedence_and_24h_cooldown(self) -> None:
        def handler(call: dict) -> FakeResponse:
            qinput = call["variables"]["input"]
            for forbidden in ("name", "names", "text"):
                self.assertNotIn(forbidden, qinput)
            self.assertEqual(qinput["sort"], "NAME")
            self.assertEqual(qinput["direction"], "ASC")
            self.assertEqual(qinput["per_page"], constants.STASHDB_TAGS_PER_PAGE)
            page = qinput["page"]
            if page == 1:
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryTags": {
                                "count": 3,
                                "tags": [
                                    {
                                        "id": "t-alias-first",
                                        "name": "AliasHolder",
                                        "aliases": ["SharedTerm", "OnlyAlias"],
                                        "updated": "2025-12-01T10:00:00Z",
                                    },
                                    {
                                        "id": "t-alpha",
                                        "name": "TagAlpha",
                                        "aliases": ["AlphaAlias"],
                                        "updated": "2025-12-02T10:00:00Z",
                                    },
                                ],
                            }
                        }
                    }
                )
            return FakeResponse(
                json_data={
                    "data": {
                        "queryTags": {
                            "count": 3,
                            "tags": [
                                {
                                    "id": "t-canonical",
                                    "name": "SharedTerm",
                                    "aliases": [],
                                    "updated": "2025-12-03T10:00:00Z",
                                }
                            ],
                        }
                    }
                }
            )

        client, session = self._make_client(handler)
        # Canonical name on page 2 must win over alias on page 1
        self.assertEqual(client.find_tag_id("sharedterm"), "t-canonical")
        self.assertEqual(len(session.calls), 2)

        # Subsequent lookups hit memory/cache within 24h cooldown (0 calls)
        self.assertEqual(client.find_tag_id("ONLYALIAS"), "t-alias-first")
        self.assertEqual(client.find_tag_id("tagalpha"), "t-alpha")
        self.assertIsNone(client.find_tag_id("NoSuchTag"))
        self.assertEqual(len(session.calls), 2)

        # Fresh StashDbClient instance backed by the same SQLite cache also uses 24h cooldown
        self.clock.now += 100.0
        fresh_client, fresh_session = self._make_client(
            lambda _c: self.fail("Should not query StashDB within 24h cooldown")
        )
        self.assertEqual(fresh_client.find_tag_id("AlphaAlias"), "t-alpha")
        self.assertEqual(fresh_client.find_tag_id("SharedTerm"), "t-canonical")
        self.assertEqual(len(fresh_session.calls), 0)

    def test_delta_sync_watermark_floor_merge_eviction_and_14d_resync(self) -> None:
        from datetime import UTC, datetime, timedelta

        phase = "initial"
        query_inputs: list[dict] = []

        def handler(call: dict) -> FakeResponse:
            qinput = call["variables"]["input"]
            query_inputs.append(qinput)
            for forbidden in ("name", "names", "text"):
                self.assertNotIn(forbidden, qinput)
            if phase == "initial":
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryTags": {
                                "count": 3,
                                "tags": [
                                    {
                                        "id": "t-old",
                                        "name": "OldTag",
                                        "aliases": [],
                                        "updated": "2024-01-01T00:00:00Z",
                                    },
                                    {
                                        "id": "t-holder",
                                        "name": "HolderTag",
                                        "aliases": ["StolenAlias", "KeptAlias"],
                                        "updated": "2024-01-02T00:00:00Z",
                                    },
                                    {
                                        "id": "t-deleted-pure",
                                        "name": "DeletedPureTag",
                                        "aliases": [],
                                        "updated": "2024-01-03T00:00:00Z",
                                    },
                                ],
                            }
                        }
                    }
                )
            if phase == "delta_merge":
                # Delta stops at watermark; t-target claims "OldTag" (merge) and "StolenAlias"
                return FakeResponse(
                    json_data={
                        "data": {
                            "queryTags": {
                                "count": 2,
                                "tags": [
                                    {
                                        "id": "t-target",
                                        "name": "TargetTag",
                                        "aliases": ["OldTag", "StolenAlias"],
                                        "updated": datetime.fromtimestamp(
                                            self.clock.now + 60, tz=UTC
                                        ).isoformat(),
                                    },
                                    {
                                        "id": "t-older-stop",
                                        "name": "OlderStopTag",
                                        "aliases": [],
                                        "updated": "2020-01-01T00:00:00Z",
                                    },
                                ],
                            }
                        }
                    }
                )
            # phase == "full_14d" -> t-deleted-pure is absent and must be removed
            return FakeResponse(
                json_data={
                    "data": {
                        "queryTags": {
                            "count": 1,
                            "tags": [
                                {
                                    "id": "t-target",
                                    "name": "TargetTag",
                                    "aliases": ["OldTag", "StolenAlias"],
                                    "updated": "2025-12-20T00:00:00Z",
                                }
                            ],
                        }
                    }
                }
            )

        client, _ = self._make_client(handler)
        self.assertEqual(client.find_tag_id("OldTag"), "t-old")
        self.assertEqual(client.find_tag_id("DeletedPureTag"), "t-deleted-pure")

        # Watermark floor: all initial tags were from 2024, so watermark must be now - 24h
        _, meta = self.cache.get_metadata(self.endpoint, "tag_catalog", "all", ttl_seconds=None)
        expected_floor = (
            datetime.fromtimestamp(self.clock.now, tz=UTC) - timedelta(hours=24)
        ).isoformat()
        self.assertEqual(meta["watermark"], expected_floor)

        # Advance > 24h (still < 14d) -> incremental UPDATED_AT DESC sync + merge eviction
        phase = "delta_merge"
        query_inputs.clear()
        self.clock.now += constants.CACHE_TAG_CATALOG_COOLDOWN_SECONDS + 10.0
        self.assertEqual(client.find_tag_id("OldTag"), "t-target")
        self.assertEqual(client.find_tag_id("StolenAlias"), "t-target")
        self.assertEqual(client.find_tag_id("KeptAlias"), "t-holder")
        self.assertEqual(query_inputs[0]["sort"], "UPDATED_AT")
        self.assertEqual(query_inputs[0]["direction"], "DESC")

        # t-old must have been evicted and StolenAlias removed from t-holder
        _, meta_after_delta = self.cache.get_metadata(
            self.endpoint, "tag_catalog", "all", ttl_seconds=None
        )
        self.assertNotIn("t-old", meta_after_delta["tags"])
        self.assertEqual(meta_after_delta["tags"]["t-holder"]["aliases"], ["KeptAlias"])
        # DeletedPureTag is still present until full resync (stash-box omits soft-deletes from queryTags)
        self.assertIn("t-deleted-pure", meta_after_delta["tags"])
        # Because delta included a newer timestamp (now + 60s), watermark advanced beyond now - 24h
        self.assertGreater(
            parse_iso_timestamp(meta_after_delta["watermark"]),
            datetime.fromtimestamp(self.clock.now, tz=UTC) - timedelta(hours=24),
        )

        # Advance past 14d full resync -> NAME ASC full rebuild purges DeletedPureTag
        phase = "full_14d"
        query_inputs.clear()
        self.clock.now += constants.CACHE_FULL_RESYNC_SECONDS + 10.0
        self.assertIsNone(client.find_tag_id("DeletedPureTag"))
        self.assertEqual(client.find_tag_id("TargetTag"), "t-target")
        self.assertEqual(query_inputs[0]["sort"], "NAME")
        self.assertEqual(query_inputs[0]["direction"], "ASC")

    def test_catalog_error_resilience_and_cache_disabled_mode(self) -> None:
        # 1) Initial full sync error returns None and caches nothing
        err_client, _ = self._make_client(lambda _c: FakeResponse(status_code=500, text="err"))
        self.assertIsNone(err_client.find_tag_id("AnyTag"))
        hit, _ = self.cache.get_metadata(self.endpoint, "tag_catalog", "all", ttl_seconds=None)
        self.assertFalse(hit)

        # 2) Seed valid catalog, advance past 24h, then fail delta sync -> falls back without bumping checked_at
        seed_client, _ = self._make_client(
            lambda _c: FakeResponse(
                json_data={
                    "data": {
                        "queryTags": {
                            "count": 1,
                            "tags": [
                                {
                                    "id": "t-seeded",
                                    "name": "SeededTag",
                                    "aliases": [],
                                    "updated": "2025-12-01T00:00:00Z",
                                }
                            ],
                        }
                    }
                }
            )
        )
        self.assertEqual(seed_client.find_tag_id("SeededTag"), "t-seeded")
        seed_checked_at = self.clock.now

        self.clock.now += constants.CACHE_TAG_CATALOG_COOLDOWN_SECONDS + 5.0
        fail_delta_client, _ = self._make_client(
            lambda _c: FakeResponse(status_code=500, text="delta err")
        )
        self.assertEqual(fail_delta_client.find_tag_id("SeededTag"), "t-seeded")
        _, meta = self.cache.get_metadata(self.endpoint, "tag_catalog", "all", ttl_seconds=None)
        self.assertEqual(meta["checked_at"], seed_checked_at)

        # 3) Cache-disabled StashDbClient downloads unfiltered catalog once into memory and reuses it
        no_cache_client, no_cache_session = self._make_client(
            lambda _c: FakeResponse(
                json_data={
                    "data": {
                        "queryTags": {
                            "count": 1,
                            "tags": [
                                {
                                    "id": "t-mem",
                                    "name": "MemTag",
                                    "aliases": ["MemAlias"],
                                    "updated": "2025-12-01T00:00:00Z",
                                }
                            ],
                        }
                    }
                }
            ),
            use_cache=False,
        )
        self.assertEqual(no_cache_client.find_tag_id("memtag"), "t-mem")
        self.assertEqual(no_cache_client.find_tag_id("memalias"), "t-mem")
        self.assertEqual(len(no_cache_session.calls), 1)
        for forbidden in ("name", "names", "text"):
            self.assertNotIn(forbidden, no_cache_session.calls[0]["variables"]["input"])

    def test_tpdb_client_never_sends_local_tag_names(self) -> None:
        client = TpdbClient("https://theporndb.net/graphql", "tpdb-key")
        with (
            patch("TpdbClient.requests.get") as mock_get,
            patch("TpdbClient.logger") as mock_logger,
        ):
            mock_get.return_value = FakeResponse(
                status_code=200,
                json_data={"data": [], "meta": {"last_page": 1}},
            )
            self.assertIsNone(client.find_tag_id("PrivateTagA"))
            self.assertIsNone(client.find_tag_id("PrivateTagB"))
            mock_get.assert_not_called()
            mock_logger.warning.assert_called_once()
            mock_logger.debug.assert_called_once()

            scenes = client.query_scenes_by_tag("tpdb-tag-1", "SecretLocalTagName")
            self.assertEqual(scenes, [])
            mock_get.assert_called_once()
            requested_url = mock_get.call_args.args[0]
            self.assertIn("tags[tpdb-tag-1]=", requested_url)
            self.assertNotIn("SecretLocalTagName", requested_url)


if __name__ == "__main__":
    unittest.main()
