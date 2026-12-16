import json
import logging
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _ensure_stashapi_stub() -> None:
    if "stashapi" not in sys.modules:
        stashapi_mod = types.ModuleType("stashapi")
        stashapp_mod = types.ModuleType("stashapi.stashapp")
        log_mod = types.ModuleType("stashapi.log")

        class _DummyStashInterface:
            def __init__(self, *args, **kwargs):
                pass

        for fn_name in ("trace", "debug", "info", "warning", "error", "progress"):
            setattr(log_mod, fn_name, lambda *_a, **_kw: None)

        stashapp_mod.StashInterface = _DummyStashInterface
        stashapi_mod.stashapp = stashapp_mod
        stashapi_mod.log = log_mod
        sys.modules["stashapi"] = stashapi_mod
        sys.modules["stashapi.stashapp"] = stashapp_mod
        sys.modules["stashapi.log"] = log_mod


class _StubLogger:
    def __init__(self):
        self.warnings: list[str] = []

    def trace(self, *_a, **_kw):
        pass

    def debug(self, *_a, **_kw):
        pass

    def info(self, *_a, **_kw):
        pass

    def warning(self, msg, *_a, **_kw):
        self.warnings.append(str(msg))

    def error(self, *_a, **_kw):
        pass

    def progress(self, *_a, **_kw):
        pass


_ensure_stashapi_stub()

import CompleteTheStash
from constants import LOCAL_SCENES_PER_PAGE, NEEDS_MATCH_TAG_NAME, STASHDB_ENDPOINT
from FingerprintMatcher import (
    FingerprintIndex,
    extract_local_scene_fingerprints,
    extract_stashbox_fingerprints,
    parse_phash,
)
from graphql_queries import BULK_SCENE_UPDATE_MUTATION, LOCAL_SCENE_FINGERPRINT_FRAGMENT
from LocalStashClient import LocalStashClient
from StashboxCache import StashboxCache
from StashCompleter import StashCompleter
from StashDbClient import StashDbClient


class TestFingerprintMatcher(unittest.TestCase):
    def test_parse_phash_variants_and_invalid(self):
        self.assertEqual(parse_phash("00000000000000ff"), 255)
        self.assertEqual(parse_phash("0xFF"), 255)
        self.assertEqual(parse_phash("  ff  "), 255)
        self.assertEqual(parse_phash("ffffffffffffffff"), (1 << 64) - 1)
        self.assertIsNone(parse_phash(None))
        self.assertIsNone(parse_phash(""))
        self.assertIsNone(parse_phash("not-hex"))
        self.assertIsNone(parse_phash("1" * 17))

    def test_extract_fingerprints_normalizes_and_deduplicates(self):
        remote_scene = {
            "id": "sb-1",
            "fingerprints": [
                {"algorithm": "OSHASH", "hash": "  AABB1122  ", "duration": 600.4},
                {"algorithm": "OSHASH", "hash": "aabb1122", "duration": 600.4},
                {"algorithm": "MD5", "hash": "DEADBEEF", "duration": 600},
                {"algorithm": "PHASH", "hash": "ff", "duration": None},
                {"algorithm": "UNKNOWN", "hash": "1234", "duration": 100},
            ],
        }
        self.assertEqual(
            set(extract_stashbox_fingerprints(remote_scene)),
            {
                ("OSHASH", "aabb1122", 600),
                ("MD5", "deadbeef", 600),
                ("PHASH", "00000000000000ff", None),
            },
        )

        local_scene = {
            "id": "local-1",
            "files": [
                {
                    "duration": 599.6,
                    "fingerprints": [
                        {"type": "oshash", "value": "AABB1122"},
                        {"type": "phash", "value": "0x00000000000000FF"},
                        {"type": "crc32", "value": "11223344"},
                    ],
                }
            ],
        }
        self.assertEqual(
            set(extract_local_scene_fingerprints(local_scene)),
            {
                ("OSHASH", "aabb1122", 600),
                ("PHASH", "00000000000000ff", 600),
            },
        )

    def test_index_exact_matches_ignore_duration(self):
        index = FingerprintIndex.from_stashbox_scenes(
            [
                {
                    "id": "sb-oshash",
                    "fingerprints": [{"algorithm": "OSHASH", "hash": "1122334455667788", "duration": 100}],
                },
                {
                    "id": "sb-md5",
                    "fingerprints": [{"algorithm": "MD5", "hash": "00112233445566778899aabbccddeeff", "duration": 100}],
                },
                {
                    "id": "sb-phash",
                    "fingerprints": [{"algorithm": "PHASH", "hash": "a0a0a0a0a0a0a0a0", "duration": 100}],
                },
            ]
        )

        self.assertEqual(
            index.find_best_match([("OSHASH", "1122334455667788", 9999)]),
            ("sb-oshash", "OSHASH", 0),
        )
        self.assertEqual(
            index.find_best_match([("MD5", "00112233445566778899aabbccddeeff", None)]),
            ("sb-md5", "MD5", 0),
        )
        self.assertEqual(
            index.find_best_match([("PHASH", "a0a0a0a0a0a0a0a0", 5000)]),
            ("sb-phash", "PHASH", 0),
        )

    def test_index_fuzzy_phash_and_duration_tolerance(self):
        base = 0x123456789ABCDEF0
        index = FingerprintIndex.from_stashbox_scenes(
            [
                {
                    "id": "sb-short",
                    "fingerprints": [{"algorithm": "PHASH", "hash": f"{base:016x}", "duration": 100}],
                },
                {
                    "id": "sb-long",
                    "fingerprints": [{"algorithm": "PHASH", "hash": f"{(base ^ 0xFFFF000000000000):016x}", "duration": 1000}],
                },
                {
                    "id": "sb-nodur",
                    "fingerprints": [{"algorithm": "PHASH", "hash": f"{0x0F0F0F0F0F0F0F0F:016x}", "duration": None}],
                },
            ]
        )

        # Hamming distance 4 across different bit regions matches when duration within 30s tolerance
        dist4 = base ^ 0x0000000100010011
        self.assertEqual(
            index.find_best_match([("PHASH", f"{dist4:016x}", 130)]),
            ("sb-short", "PHASH", 4),
        )
        # Duration diff 31s exceeds max(30, int(0.1*100))=30 -> rejected
        self.assertIsNone(
            index.find_best_match([("PHASH", f"{dist4:016x}", 131)])
        )
        # Missing duration allows fuzzy match
        self.assertEqual(
            index.find_best_match([("PHASH", f"{dist4:016x}", None)]),
            ("sb-short", "PHASH", 4),
        )
        self.assertEqual(
            index.find_best_match([("PHASH", f"{(0x0F0F0F0F0F0F0F0F ^ 0x3):016x}", 1234)]),
            ("sb-nodur", "PHASH", 2),
        )
        # Distance 5 rejected even with identical duration
        dist5 = base ^ 0x0000000100010013
        self.assertIsNone(
            index.find_best_match([("PHASH", f"{dist5:016x}", 100)])
        )
        # Longer remote scene (1000s -> 10% = 100s tolerance): diff=95 allowed, diff=105 rejected
        long_cand = (base ^ 0xFFFF000000000000) ^ 0x0000000000000007  # distance 3
        self.assertEqual(
            index.find_best_match([("PHASH", f"{long_cand:016x}", 1095)]),
            ("sb-long", "PHASH", 3),
        )
        self.assertIsNone(
            index.find_best_match([("PHASH", f"{long_cand:016x}", 1105)])
        )

    def test_index_prefers_exact_over_fuzzy(self):
        base = 0x1111222233334444
        index = FingerprintIndex.from_stashbox_scenes(
            [
                {
                    "id": "sb-fuzzy",
                    "fingerprints": [{"algorithm": "PHASH", "hash": f"{(base ^ 0x1):016x}", "duration": 200}],
                },
                {
                    "id": "sb-exact",
                    "fingerprints": [{"algorithm": "OSHASH", "hash": "deadc0de", "duration": 200}],
                },
            ]
        )
        match = index.find_best_match(
            [
                ("PHASH", f"{base:016x}", 200),
                ("OSHASH", "deadc0de", 200),
            ]
        )
        self.assertEqual(match, ("sb-exact", "OSHASH", 0))


class TestCacheAndClients(unittest.TestCase):
    def test_stashdb_fragment_contains_fingerprints(self):
        self.assertIn("fingerprints", StashDbClient._SCENE_FRAGMENT)
        self.assertIn("algorithm", StashDbClient._SCENE_FRAGMENT)
        self.assertIn("duration", StashDbClient._SCENE_FRAGMENT)

    def test_stashbox_cache_non_destructive_v3_to_v4_and_fp_crud(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "cache.sqlite"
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
                CREATE INDEX idx_scene_entities_scene_cov
                    ON scene_entities (endpoint, scene_id, entity_type, entity_id);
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
                PRAGMA user_version = 3;
                """
            )
            conn.execute(
                "INSERT INTO scenes VALUES (?, ?, ?, ?)",
                (STASHDB_ENDPOINT, "sb-existing", "2026-12-01T00:00:00Z", json.dumps({"id": "sb-existing"})),
            )
            conn.execute(
                "INSERT INTO scene_entities VALUES (?, ?, ?, ?)",
                (STASHDB_ENDPOINT, "performer", "perf-1", "sb-existing"),
            )
            conn.execute(
                "INSERT INTO entity_sync VALUES (?, ?, ?, ?, ?, ?)",
                (STASHDB_ENDPOINT, "performer", "perf-1", "2026-12-01T00:00:00Z", 10.0, 10.0),
            )
            conn.execute(
                "INSERT INTO metadata_cache VALUES (?, ?, ?, ?, ?)",
                (STASHDB_ENDPOINT, "tag_id", "tag-a", json.dumps("t-a"), 10.0),
            )
            conn.commit()
            conn.close()

            with StashboxCache(db_path) as cache:
                self.assertEqual(cache._conn.execute("PRAGMA user_version").fetchone()[0], 4)
                # Existing v3 rows survived upgrade
                scenes = cache.get_scenes_for_entities(STASHDB_ENDPOINT, "performer", ["perf-1"])
                self.assertEqual([s["id"] for s in scenes["perf-1"]], ["sb-existing"])
                hit, val = cache.get_metadata(STASHDB_ENDPOINT, "tag_id", "tag-a", ttl_seconds=None)
                self.assertTrue(hit)
                self.assertEqual(val, "t-a")

                ep = f"http://localhost:9999|{STASHDB_ENDPOINT}"
                cache.replace_local_scene_fingerprints(
                    ep,
                    [
                        ("l-1", "OSHASH", "aaaa", 120),
                        ("l-1", "PHASH", "0000000000000001", 120),
                        ("l-2", "MD5", "bbbb", None),
                    ],
                )
                self.assertEqual(
                    set(cache.iter_local_scene_fingerprints(ep)),
                    {
                        ("l-1", "OSHASH", "aaaa", 120),
                        ("l-1", "PHASH", "0000000000000001", 120),
                        ("l-2", "MD5", "bbbb", None),
                    },
                )

                # Upsert replaces l-1 fingerprints and deletes l-2
                cache.upsert_and_delete_local_scene_fingerprints(
                    ep,
                    [("l-1", "OSHASH", "cccc", 150)],
                    ["l-2"],
                )
                self.assertEqual(
                    list(cache.iter_local_scene_fingerprints(ep)),
                    [("l-1", "OSHASH", "cccc", 150)],
                )

                cache.clear()
                self.assertEqual(list(cache.iter_local_scene_fingerprints(ep)), [])

    def test_config_parses_tag_unmatched_by_fingerprint(self):
        plugin_cfg = {
            "performerTags": "SelectionTag",
            "missingStashAddress": "http://localhost:9998",
            "missingStashApiKey": "key",
        }
        cfg_default = CompleteTheStash.get_complete_the_stash_config(
            {"plugins": {"CompleteTheStash": dict(plugin_cfg)}}
        )
        self.assertFalse(cfg_default.tag_unmatched_by_fingerprint)

        cfg_enabled = CompleteTheStash.get_complete_the_stash_config(
            {"plugins": {"CompleteTheStash": {**plugin_cfg, "tagUnmatchedByFingerprint": True}}}
        )
        self.assertTrue(cfg_enabled.tag_unmatched_by_fingerprint)

    def test_local_stash_client_fingerprint_and_bulk_tag_methods(self):
        client = object.__new__(LocalStashClient)
        calls: list[tuple[str, tuple]] = []

        class _StubStash:
            def find_tag(self, tag_in):
                calls.append(("find_tag", (tag_in,)))
                return {"id": "77", "name": NEEDS_MATCH_TAG_NAME} if tag_in["name"] == "existing" else None

            def create_tag(self, tag_in):
                calls.append(("create_tag", (tag_in,)))
                return {"id": "88", "name": tag_in["name"]}

            def find_scenes(self, f, filter=None, fragment=None, get_count=False):
                calls.append(("find_scenes", (f, filter, fragment, get_count)))
                if get_count:
                    return (1, [{"id": "s1"}])
                return [{"id": "s1"}]

            def call_GQL(self, query, variables):
                calls.append(("call_GQL", (query, variables)))
                return {}

        client.local_stash = _StubStash()
        client.logger = logging.getLogger("test_local_client")

        self.assertEqual(client.get_or_create_tag("existing")["id"], "77")
        self.assertIsNone(client.get_or_create_tag("missing", create=False))
        self.assertEqual(client.get_or_create_tag("missing", create=True)["id"], "88")

        cnt, scenes = client.find_unmatched_scenes_fingerprints_paginated(
            STASHDB_ENDPOINT, 1, 50, get_count=True
        )
        self.assertEqual((cnt, scenes), (1, [{"id": "s1"}]))
        last_find = calls[-1]
        self.assertEqual(
            last_find[1][0],
            {"stash_id_endpoint": {"endpoint": STASHDB_ENDPOINT, "modifier": "IS_NULL"}},
        )
        self.assertEqual(last_find[1][2], LOCAL_SCENE_FINGERPRINT_FRAGMENT)

        client.find_all_scenes_updated_for_fingerprints_paginated(2, 100)
        self.assertEqual(
            calls[-1][1][1],
            {"page": 2, "per_page": 100, "sort": "updated_at", "direction": "DESC"},
        )

        client.find_scenes_by_tag_paginated("77", 1, 50)
        self.assertEqual(
            calls[-1][1][0],
            {"tags": {"value": ["77"], "modifier": "INCLUDES", "depth": 0}},
        )

        # Verify chunking > LOCAL_SCENES_PER_PAGE
        many_ids = [f"s-{i}" for i in range(LOCAL_SCENES_PER_PAGE + 3)]
        calls.clear()
        client.bulk_update_scene_tags(many_ids, "88", "ADD")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1][0], BULK_SCENE_UPDATE_MUTATION)
        self.assertEqual(len(calls[0][1][1]["input"]["ids"]), LOCAL_SCENES_PER_PAGE)
        self.assertEqual(len(calls[1][1][1]["input"]["ids"]), 3)
        self.assertEqual(
            calls[0][1][1]["input"]["tag_ids"],
            {"ids": ["88"], "mode": "ADD"},
        )


class _FakeStashboxClient:
    def __init__(self, performer_scenes=None, studio_scenes=None, tag_scenes=None):
        self.performer_scenes = performer_scenes or {}
        self.studio_scenes = studio_scenes or {}
        self.tag_scenes = tag_scenes or {}

    def query_scenes_by_performers(self, performer_ids):
        return {pid: self.performer_scenes.get(pid, []) for pid in performer_ids}

    def query_scenes_by_studio(self, studio_ids):
        out = []
        for sid in studio_ids:
            out.extend(self.studio_scenes.get(sid, []))
        return out

    def query_scenes_by_tags(self, tag_ids):
        out = []
        for item in tag_ids:
            tid = item[0] if isinstance(item, tuple) else item
            out.extend(self.tag_scenes.get(tid, []))
        return out

    def find_performer(self, performer_id):
        return {"id": performer_id, "name": "Remote Performer", "images": []}

    def find_studio(self, studio_id):
        return {"id": studio_id, "name": "Remote Studio", "images": []}

    def find_studio_children(self, _studio_stash_id):
        return []

    def query_studio_image(self, _stash_id):
        return None


class _FakeLocalStashClient:
    def __init__(self, performers=None, studios=None, tags=None, scenes=None):
        self.server_connection = {"Scheme": "http", "Host": "primary", "Port": 9999}
        self.performers = performers or []
        self.studios = studios or []
        self.tags = tags or {}  # tag_name -> dict
        self.child_tags = {}
        self.scenes = scenes or []
        self.bulk_updates: list[tuple[list[str], str, str]] = []
        self.unmatched_queries = 0
        self.delta_queries = 0
        self._next_tag_id = 900

    def find_tag(self, name):
        return self.tags.get(name)

    def get_or_create_tag(self, name, create=True):
        if name in self.tags:
            return self.tags[name]
        if not create:
            return None
        created = {"id": str(self._next_tag_id), "name": name}
        self._next_tag_id += 1
        self.tags[name] = created
        return created

    def find_performers(self, _performer_filter, filter=None, include_images=False):
        page = (filter or {}).get("page", 1)
        if page > 1:
            return []
        return list(self.performers)

    def find_performers_by_stash_ids(self, _endpoint, _stash_ids):
        return []

    def find_studios_by_tags(self, _tag_ids):
        return self.studios

    def find_child_studios(self, _studio_id, **_kwargs):
        return []

    def find_studios_updated_paginated(self, _page, _per_page):
        return []

    def find_child_tags(self, parent_tag_id, **_kwargs):
        return self.child_tags.get(parent_tag_id, [])

    def find_tags_updated_paginated(self, _page, _per_page):
        return []

    def find_scenes_by_stash_ids(self, endpoint, stash_ids):
        wanted = set(stash_ids)
        return [
            s
            for s in self.scenes
            if any(
                sid.get("endpoint") == endpoint and sid.get("stash_id") in wanted
                for sid in (s.get("stash_ids") or [])
            )
        ]

    def find_scenes_paginated(self, page, per_page):
        start = (page - 1) * per_page
        return self.scenes[start : start + per_page]

    def find_scenes_updated_paginated(self, endpoint, page, per_page):
        if page > 1:
            return []
        matched = [
            s
            for s in self.scenes
            if any(sid.get("endpoint") == endpoint for sid in (s.get("stash_ids") or []))
        ]
        matched.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
        return matched[:per_page]

    def find_unmatched_scenes_fingerprints_paginated(self, endpoint, page, per_page, get_count=False):
        self.unmatched_queries += 1
        unmatched = [
            s
            for s in self.scenes
            if not any(sid.get("endpoint") == endpoint for sid in (s.get("stash_ids") or []))
        ]
        start = (page - 1) * per_page
        chunk = unmatched[start : start + per_page]
        if get_count:
            return (len(unmatched), chunk)
        return chunk

    def find_all_scenes_updated_for_fingerprints_paginated(self, page, per_page):
        self.delta_queries += 1
        ordered = sorted(self.scenes, key=lambda s: s.get("updated_at") or "", reverse=True)
        start = (page - 1) * per_page
        return ordered[start : start + per_page]

    def find_scenes_by_tag_paginated(self, tag_id, page, per_page):
        matched = [
            s for s in self.scenes if any(str(t.get("id")) == str(tag_id) for t in (s.get("tags") or []))
        ]
        start = (page - 1) * per_page
        return matched[start : start + per_page]

    def bulk_update_scene_tags(self, scene_ids, tag_id, mode):
        self.bulk_updates.append((list(scene_ids), tag_id, mode))
        for scene in self.scenes:
            if str(scene.get("id")) in {str(x) for x in scene_ids}:
                tags = list(scene.get("tags") or [])
                if mode == "ADD":
                    if not any(str(t.get("id")) == str(tag_id) for t in tags):
                        tags.append({"id": str(tag_id)})
                elif mode == "REMOVE":
                    tags = [t for t in tags if str(t.get("id")) != str(tag_id)]
                scene["tags"] = tags

    def find_performer_by_stash_id(self, _ep, _sid):
        return None

    def find_studio_by_stash_id(self, _ep, _sid):
        return None

    def find_studio_by_id(self, _id):
        return None

    def find_tag_by_id(self, _id):
        return None

    def find_tag_by_stash_id(self, _ep, _sid):
        return None

    def find_tag_for_sync(self, _name):
        return None


class _FakeMissingStashClient:
    def __init__(self, existing_scenes=None):
        self.address = "http://missing:9998"
        self.scenes = list(existing_scenes or [])
        self.created_scenes: list[dict] = []
        self.destroyed_scene_ids: list[str] = []
        self._next_scene_id = 500
        self._next_tag_id = 100
        self._tags: dict[str, dict] = {}
        self._performers: dict[str, dict] = {}
        self._studios: dict[str, dict] = {}

    def find_all_scenes(self):
        return list(self.scenes)

    def find_scenes_by_stash_id(self, stash_id):
        return [
            s
            for s in self.scenes
            if any(sid.get("stash_id") == stash_id for sid in (s.get("stash_ids") or []))
        ]

    def find_scenes_by_stash_ids(self, stash_ids):
        wanted = set(stash_ids)
        return [
            s
            for s in self.scenes
            if any(sid.get("stash_id") in wanted for sid in (s.get("stash_ids") or []))
        ]

    def find_scenes_paginated(self, page, per_page):
        start = (page - 1) * per_page
        return self.scenes[start : start + per_page]

    def find_studios(self, _filter):
        return []

    def find_all_studios_for_sync(self):
        return []

    def find_all_tags_for_sync(self):
        return []

    def find_tags_by_stash_id(self, _ep, _sid):
        return []

    def find_tag_by_name_for_sync(self, _name):
        return None

    def find_performer_by_stash_id(self, stash_id):
        return self._performers.get(stash_id)

    def find_performers_by_stash_ids(self, stash_ids):
        return [self._performers[sid] for sid in stash_ids if sid in self._performers]

    def create_performer(self, data):
        sid = (data.get("stash_ids") or [{}])[0].get("stash_id", str(len(self._performers)))
        perf = {"id": str(10 + len(self._performers)), **data}
        self._performers[sid] = perf
        return perf

    def update_performer(self, data):
        return {"id": data.get("id", "10"), **data}

    def find_studio_by_stash_id(self, stash_id):
        return self._studios.get(stash_id)

    def create_studio(self, data):
        sid = (data.get("stash_ids") or [{}])[0].get("stash_id", data["name"])
        st = {"id": str(200 + len(self._studios)), **data}
        self._studios[sid] = st
        return st

    def get_or_create_tag(self, name, stash_ids=None):
        if name not in self._tags:
            self._tags[name] = {"id": str(self._next_tag_id), "name": name}
            self._next_tag_id += 1
        return self._tags[name]

    def create_scene(self, scene_data):
        created = {"id": str(self._next_scene_id), **scene_data}
        self._next_scene_id += 1
        self.created_scenes.append(created)
        self.scenes.append(created)
        return created

    def update_scene(self, _data):
        return {}

    def destroy_scene(self, scene_id):
        self.destroyed_scene_ids.append(scene_id)
        self.scenes = [s for s in self.scenes if s.get("id") != scene_id]

    def find_studios_updated_paginated(self, _page, _per_page):
        return []

    def find_tags_updated_paginated(self, _page, _per_page):
        return []


def _make_remote_scene(scene_id: str, oshash: str | None = None, phash: str | None = None, duration: int = 300):
    fps = []
    if oshash:
        fps.append({"algorithm": "OSHASH", "hash": oshash, "duration": duration})
    if phash:
        fps.append({"algorithm": "PHASH", "hash": phash, "duration": duration})
    return {
        "id": scene_id,
        "title": f"Sample Scene {scene_id}",
        "details": "Sample details",
        "release_date": "2026-01-01",
        "urls": [],
        "studio": {"id": "st-sb-1", "name": "Studio One"},
        "performers": [],
        "duration": duration,
        "code": "",
        "fingerprints": fps,
        "tags": [],
        "images": [],
    }


def _make_completer(
    *,
    tag_unmatched_by_fingerprint: bool,
    local_client: _FakeLocalStashClient,
    missing_client: _FakeMissingStashClient,
    stashbox_client: _FakeStashboxClient,
    cache: StashboxCache | None,
) -> StashCompleter:
    return StashCompleter(
        config={
            "selectionTags": ["SelectionTag"],
            "stashboxEndpoint": STASHDB_ENDPOINT,
            "sceneExcludeTags": [],
            "enableSceneHooks": False,
            "enableSceneProvenance": False,
            "tagUnmatchedByFingerprint": tag_unmatched_by_fingerprint,
        },
        logger=_StubLogger(),
        stashbox_client=stashbox_client,
        local_stash_client=local_client,
        missing_stash_client=missing_client,
        cache=cache,
    )


class TestStashCompleterFingerprintTagging(unittest.TestCase):
    def test_disabled_by_default_skips_fingerprint_sync_and_tagging(self):
        remote_scene = _make_remote_scene("sb-1", oshash="deadbeef01")
        local = _FakeLocalStashClient(
            performers=[
                {
                    "id": "lp-1",
                    "name": "Performer One",
                    "stash_ids": [{"endpoint": STASHDB_ENDPOINT, "stash_id": "p-sb-1"}],
                    "tags": [{"id": "1", "name": "SelectionTag"}],
                }
            ],
            tags={"SelectionTag": {"id": "1", "name": "SelectionTag"}},
            scenes=[
                {
                    "id": "local-1",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "stash_ids": [],
                    "files": [{"duration": 300, "fingerprints": [{"type": "oshash", "value": "deadbeef01"}]}],
                }
            ],
        )
        missing = _FakeMissingStashClient()
        sb = _FakeStashboxClient(performer_scenes={"p-sb-1": [remote_scene]})

        with tempfile.TemporaryDirectory() as tmpdir:
            with StashboxCache(Path(tmpdir) / "cache.sqlite") as cache:
                completer = _make_completer(
                    tag_unmatched_by_fingerprint=False,
                    local_client=local,
                    missing_client=missing,
                    stashbox_client=sb,
                    cache=cache,
                )
                completer.process_performers()

        self.assertEqual(local.unmatched_queries, 0)
        self.assertEqual(local.bulk_updates, [])
        self.assertEqual(len(missing.created_scenes), 1)

    def test_performers_backfill_tags_matched_local_scene_still_creates_missing_and_cleans_up(self):
        remote_new = _make_remote_scene("sb-new", oshash="aa11bb22")
        remote_existing = _make_remote_scene("sb-existing", phash="0000ffff0000ffff", duration=600)

        local = _FakeLocalStashClient(
            performers=[
                {
                    "id": "lp-1",
                    "name": "Performer One",
                    "stash_ids": [{"endpoint": STASHDB_ENDPOINT, "stash_id": "p-sb-1"}],
                    "tags": [{"id": "1", "name": "SelectionTag"}],
                }
            ],
            tags={"SelectionTag": {"id": "1", "name": "SelectionTag"}},
            scenes=[
                {
                    "id": "local-new-match",
                    "updated_at": "2026-12-02T00:00:00Z",
                    "stash_ids": [],
                    "files": [{"duration": 300, "fingerprints": [{"type": "oshash", "value": "aa11bb22"}]}],
                },
                {
                    "id": "local-existing-fuzzy",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "stash_ids": [],
                    "files": [{"duration": 610, "fingerprints": [{"type": "phash", "value": "0000ffff0000fffe"}]}],
                },
                {
                    "id": "local-nomatch",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "stash_ids": [],
                    "files": [{"duration": 300, "fingerprints": [{"type": "oshash", "value": "99999999"}]}],
                },
            ],
        )
        missing = _FakeMissingStashClient(
            existing_scenes=[
                {
                    "id": "m-existing",
                    "title": "Existing Missing Scene",
                    "details": "",
                    "stash_ids": [{"endpoint": STASHDB_ENDPOINT, "stash_id": "sb-existing"}],
                    "tags": [],
                }
            ]
        )
        sb = _FakeStashboxClient(performer_scenes={"p-sb-1": [remote_new, remote_existing]})

        with tempfile.TemporaryDirectory() as tmpdir:
            with StashboxCache(Path(tmpdir) / "cache.sqlite") as cache:
                completer = _make_completer(
                    tag_unmatched_by_fingerprint=True,
                    local_client=local,
                    missing_client=missing,
                    stashbox_client=sb,
                    cache=cache,
                )
                completer.process_performers()

                # Matched scene was STILL created in missing Stash
                self.assertEqual(len(missing.created_scenes), 1)
                self.assertEqual(
                    missing.created_scenes[0]["stash_ids"][0]["stash_id"],
                    "sb-new",
                )

                # Both unmatched local scenes (matching new + pre-existing missing scene) got tagged
                tag_id = local.tags[NEEDS_MATCH_TAG_NAME]["id"]
                add_calls = [c for c in local.bulk_updates if c[2] == "ADD"]
                self.assertEqual(len(add_calls), 1)
                self.assertEqual(set(add_calls[0][0]), {"local-new-match", "local-existing-fuzzy"})
                self.assertEqual(add_calls[0][1], tag_id)

                # Simulate user identifying local-new-match in Stash with sb-new
                local.scenes[0]["stash_ids"] = [{"endpoint": STASHDB_ENDPOINT, "stash_id": "sb-new"}]
                local.scenes[0]["updated_at"] = "2026-12-03T00:00:00Z"

                prev_unmatched_queries = local.unmatched_queries
                completer.remove_newly_added_scenes()
                remove_calls = [c for c in local.bulk_updates if c[2] == "REMOVE"]
                self.assertEqual(len(remove_calls), 1)
                self.assertEqual(remove_calls[0][0], ["local-new-match"])
                self.assertEqual(missing.destroyed_scene_ids, ["500"])

                # Next run uses incremental delta sync instead of full unmatched backfill
                local.bulk_updates.clear()
                completer.process_performers()
                self.assertEqual(local.unmatched_queries, prev_unmatched_queries)
                self.assertGreater(local.delta_queries, 0)
                fp_key = completer._local_fingerprint_cache_key(STASHDB_ENDPOINT)
                cached_ids = {sid for sid, _, _, _ in cache.iter_local_scene_fingerprints(fp_key)}
                self.assertNotIn("local-new-match", cached_ids)
                self.assertIn("local-existing-fuzzy", cached_ids)

    def test_process_studios_tags_and_all_run_fingerprint_tagging(self):
        studio_scene = _make_remote_scene("sb-studio-1", oshash="st111111")
        tag_scene = _make_remote_scene("sb-tag-1", oshash="tg222222")
        local = _FakeLocalStashClient(
            studios=[
                {
                    "id": "ls-1",
                    "name": "Studio One",
                    "stash_ids": [{"endpoint": STASHDB_ENDPOINT, "stash_id": "st-sb-1"}],
                    "tags": [{"id": "1", "name": "SelectionTag"}],
                }
            ],
            tags={"SelectionTag": {"id": "1", "name": "SelectionTag"}},
            scenes=[
                {
                    "id": "local-studio-match",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "stash_ids": [],
                    "files": [{"duration": 300, "fingerprints": [{"type": "oshash", "value": "st111111"}]}],
                },
                {
                    "id": "local-tag-match",
                    "updated_at": "2026-12-01T00:00:00Z",
                    "stash_ids": [],
                    "files": [{"duration": 300, "fingerprints": [{"type": "oshash", "value": "tg222222"}]}],
                },
            ],
        )
        local.child_tags = {
            "1": [
                {
                    "id": "2",
                    "name": "Tag One",
                    "stash_ids": [{"endpoint": STASHDB_ENDPOINT, "stash_id": "t-sb-1"}],
                    "children": [],
                }
            ]
        }
        missing = _FakeMissingStashClient()
        sb = _FakeStashboxClient(
            studio_scenes={"st-sb-1": [studio_scene]},
            tag_scenes={"t-sb-1": [tag_scene]},
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            with StashboxCache(Path(tmpdir) / "cache.sqlite") as cache:
                completer = _make_completer(
                    tag_unmatched_by_fingerprint=True,
                    local_client=local,
                    missing_client=missing,
                    stashbox_client=sb,
                    cache=cache,
                )
                # process_all scans local fingerprints once and tags both matches together
                completer.process_all()
                add_calls = [c for c in local.bulk_updates if c[2] == "ADD"]
                self.assertEqual(len(add_calls), 1)
                self.assertEqual(set(add_calls[0][0]), {"local-studio-match", "local-tag-match"})

                # Re-running skips scenes already carrying cts_needs_match (no redundant ADD)
                local.bulk_updates.clear()
                completer.process_studios()
                self.assertEqual(local.bulk_updates, [])

                # Standalone process_studios and process_tags tag fresh unmatched scenes
                for scene in local.scenes:
                    scene["tags"] = []
                local.bulk_updates.clear()
                completer.process_studios()
                self.assertEqual(local.bulk_updates, [(["local-studio-match"], "900", "ADD")])

                local.bulk_updates.clear()
                completer.process_tags()
                self.assertEqual(local.bulk_updates, [(["local-tag-match"], "900", "ADD")])

    def test_warns_when_cached_stashdb_scenes_lack_fingerprints(self):
        legacy_cached_scene = {
            "id": "sb-legacy",
            "title": "Legacy Cached Scene",
            "studio": {"id": "st-sb-1", "name": "Studio One"},
            "performers": [],
            "tags": [],
        }
        local = _FakeLocalStashClient()
        missing = _FakeMissingStashClient()
        sb = _FakeStashboxClient()
        completer = _make_completer(
            tag_unmatched_by_fingerprint=True,
            local_client=local,
            missing_client=missing,
            stashbox_client=sb,
            cache=None,
        )
        matched = completer._tag_unmatched_local_scenes_by_fingerprint([legacy_cached_scene])
        self.assertEqual(matched, [])
        self.assertTrue(
            any("Clear StashDB Cache" in w for w in completer.logger.warnings),
            f"Expected cache warning, got {completer.logger.warnings}",
        )


if __name__ == "__main__":
    unittest.main()
