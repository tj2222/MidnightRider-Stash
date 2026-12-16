import base64
import mimetypes
from typing import Any

import requests
from stashapi.stashapp import StashInterface

from constants import (
    DEFAULT_IMAGE_FORMAT,
    LOCAL_SCENES_PER_PAGE,
    LOCAL_STUDIOS_PER_PAGE,
    REQUEST_TIMEOUT_SECONDS,
)
from graphql_queries import (
    BULK_SCENE_UPDATE_MUTATION,
    LOCAL_SCENE_FINGERPRINT_FRAGMENT,
    LOCAL_SCENE_NEEDS_MATCH_FRAGMENT,
    LOCAL_STUDIO_HIERARCHY_FRAGMENT,
    LOCAL_STUDIO_SYNC_FRAGMENT,
    LOCAL_TAG_SYNC_FRAGMENT,
    SCENE_FRAGMENT,
    SCENE_UPDATED_FRAGMENT,
)
from stash_types import Performer, Scene, ServerConnection, Studio, Tag


def _coerce_numeric_id(entity_id: int | str) -> int | str:
    """Convert numeric string IDs to int so stashapi queries by ID instead of name."""
    if isinstance(entity_id, str) and entity_id.isdigit():
        return int(entity_id)
    return entity_id


class LocalStashClient:
    def __init__(self, server_connection: ServerConnection, logger: Any) -> None:
        self.server_connection = server_connection
        self.local_stash = StashInterface(server_connection)
        self.logger = logger
        self._image_session: requests.Session | None = None

    def _get_image_session(self) -> requests.Session:
        if self._image_session is None:
            session = requests.Session()
            cookie = self.server_connection.get("SessionCookie") or {}
            if cookie.get("Name"):
                session.cookies.set(
                    cookie.get("Name"),
                    cookie.get("Value"),
                    domain=cookie.get("Domain"),
                    path=cookie.get("Path"),
                    secure=cookie.get("Secure"),
                )
            api_key = self.server_connection.get("apikey")
            if api_key:
                session.headers["ApiKey"] = api_key
            self._image_session = session
        return self._image_session

    def download_image(self, image_url: str | None, label: str = "image") -> str | None:
        if not image_url:
            return None
        try:
            response = self._get_image_session().get(image_url, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "")
            image_type = mimetypes.guess_extension(content_type)
            image_type = image_type.lstrip(".") if image_type else DEFAULT_IMAGE_FORMAT

            image_data = base64.b64encode(response.content).decode("utf-8")
            data_url = f"data:image/{image_type};base64,{image_data}"
            self.logger.debug(f"Downloaded image for {label}")
            return data_url
        except requests.RequestException as e:
            self.logger.error(f"Failed to download image for {label}: {e!s}")
            return None

    def download_performer_image(self, performer: Performer) -> str | None:
        return self.download_image(
            performer.get("image_path"),
            f"performer {performer.get('name', 'Unknown')}",
        )

    def download_studio_image(self, studio: Studio) -> str | None:
        return self.download_image(
            studio.get("image_path"),
            f"studio {studio.get('name', 'Unknown')}",
        )

    @staticmethod
    def create_with_server_connect(server_connection: ServerConnection, logger: Any) -> "LocalStashClient":
        return LocalStashClient(server_connection, logger)

    @staticmethod
    def create_with_api_key(scheme: str, host: str, port: int, api_key: str, logger: Any) -> "LocalStashClient":
        return LocalStashClient(
            {
                "scheme": scheme,
                "host": host,
                "port": port,
                "apikey": api_key,
            },
            logger,
        )

    def get_configuration(self) -> dict[str, Any]:
        return self.local_stash.get_configuration()

    def find_tag(self, tag_name: str) -> Tag | None:
        return self.local_stash.find_tag({"name": tag_name})

    def find_tag_by_id(self, tag_id: int | str) -> Tag | None:
        return self.local_stash.find_tag(
            _coerce_numeric_id(tag_id), False, LOCAL_TAG_SYNC_FRAGMENT
        )

    def find_tag_by_stash_id(self, endpoint: str, stash_id: str) -> Tag | None:
        try:
            tags = self.local_stash.find_tags(
                {
                    "stash_id_endpoint": {
                        "endpoint": endpoint,
                        "stash_id": stash_id,
                        "modifier": "EQUALS",
                    }
                },
                fragment=LOCAL_TAG_SYNC_FRAGMENT,
            )
            return tags[0] if tags else None
        except Exception as exc:
            self.logger.debug(f"Local tag stash_id_endpoint lookup failed ({exc}).")
            return None

    def find_tag_for_sync(self, tag_name: str) -> Tag | None:
        return self.local_stash.find_tag({"name": tag_name}, False, LOCAL_TAG_SYNC_FRAGMENT)

    def find_tags_updated_paginated(self, page: int, per_page: int) -> list[Tag]:
        return self.local_stash.find_tags(
            {},
            filter={
                "page": page,
                "per_page": per_page,
                "sort": "updated_at",
                "direction": "DESC",
            },
            fragment=LOCAL_TAG_SYNC_FRAGMENT,
        )

    def find_performers(
        self,
        performer_filter: dict[str, Any],
        filter: dict[str, Any],
        include_images: bool = False,
    ) -> list[Performer]:
        performers = self.local_stash.find_performers(performer_filter, filter)
        if include_images and performers:
            for performer in performers:
                data_url = self.download_performer_image(performer)
                if data_url:
                    performer["image"] = data_url
        return performers

    def find_scene_by_id(self, scene_id: int) -> Scene | None:
        return self.local_stash.find_scene(scene_id)

    def find_performers_by_stash_ids(self, endpoint: str, stash_ids: list[str]) -> list[Performer]:
        """Find local performers matching any stash_id in `stash_ids` for `endpoint`."""
        if not stash_ids:
            return []
        try:
            return self.local_stash.find_performers(
                {
                    "stash_ids_endpoint": {
                        "endpoint": endpoint,
                        "stash_ids": stash_ids,
                        "modifier": "EQUALS",
                    }
                }
            )
        except Exception as exc:
            self.logger.warning(
                f"Batch local performer stash_ids_endpoint query failed ({exc}); falling back to per-ID queries."
            )
            performers: list[Performer] = []
            seen_ids: set[int | str] = set()
            for sid in stash_ids:
                for performer in self.local_stash.find_performers(
                    {
                        "stash_id_endpoint": {
                            "stash_id": sid,
                            "endpoint": endpoint,
                            "modifier": "EQUALS",
                        }
                    }
                ):
                    performer_id = performer.get("id")
                    if performer_id is not None and performer_id not in seen_ids:
                        seen_ids.add(performer_id)
                        performers.append(performer)
            return performers

    def find_all_scenes(self) -> list[Scene]:
        return self.local_stash.find_scenes(fragment=SCENE_FRAGMENT)

    def find_scenes_paginated(self, page: int, per_page: int) -> list[Scene]:
        """Find scenes with pagination support."""
        filter = {"page": page, "per_page": per_page}
        return self.local_stash.find_scenes(filter=filter, fragment=SCENE_FRAGMENT)

    def find_scenes_updated_paginated(
        self, endpoint: str, page: int, per_page: int
    ) -> list[Scene]:
        """Find scenes having a stash_id for `endpoint`, sorted newest updated_at first."""
        return self.local_stash.find_scenes(
            {
                "stash_id_endpoint": {
                    "endpoint": endpoint,
                    "modifier": "NOT_NULL",
                }
            },
            filter={
                "page": page,
                "per_page": per_page,
                "sort": "updated_at",
                "direction": "DESC",
            },
            fragment=SCENE_UPDATED_FRAGMENT,
        )

    def find_scenes_by_stash_ids(self, endpoint: str, stash_ids: list[str]) -> list[Scene]:
        """Find local scenes matching any stash_id in `stash_ids` for `endpoint`."""
        if not stash_ids:
            return []
        return self.local_stash.find_scenes(
            {
                "stash_ids_endpoint": {
                    "endpoint": endpoint,
                    "stash_ids": stash_ids,
                    "modifier": "EQUALS",
                }
            },
            fragment=SCENE_FRAGMENT,
        )

    def find_studio_by_stash_id(self, endpoint: str, stash_id: str) -> Studio | None:
        studios = self.local_stash.find_studios(
            {
                "stash_id_endpoint": {
                    "endpoint": endpoint,
                    "stash_id": stash_id,
                    "modifier": "EQUALS",
                }
            },
            fragment=LOCAL_STUDIO_SYNC_FRAGMENT,
        )
        return studios[0] if studios else None

    def find_studio_by_id(self, studio_id: int | str) -> Studio | None:
        return self.local_stash.find_studio(
            _coerce_numeric_id(studio_id), False, LOCAL_STUDIO_SYNC_FRAGMENT
        )

    def find_studios_updated_paginated(self, page: int, per_page: int) -> list[Studio]:
        return self.local_stash.find_studios(
            {},
            filter={
                "page": page,
                "per_page": per_page,
                "sort": "updated_at",
                "direction": "DESC",
            },
            fragment=LOCAL_STUDIO_SYNC_FRAGMENT,
        )

    def find_studios_by_tags(self, tag_ids: list[str]):
        studios = []
        page = 1
        while True:
            result = self.local_stash.find_studios(
                {
                    "tags": {"value": tag_ids, "modifier": "INCLUDES"},
                },
                {
                    "page": page,
                    "per_page": LOCAL_STUDIOS_PER_PAGE,
                },
                fragment=LOCAL_STUDIO_HIERARCHY_FRAGMENT,
            )
            studios.extend(result)
            self.logger.debug(
                f"Local Stash find_studios_by_tags: page {page} returned {len(result)} studio(s) "
                f"({len(studios)} total)."
            )
            if len(result) < LOCAL_STUDIOS_PER_PAGE:
                break
            page += 1
        return studios

    def find_child_studios(
        self, parent_studio_id: str | int, fragment: str = LOCAL_STUDIO_HIERARCHY_FRAGMENT
    ) -> list[Studio]:
        studios: list[Studio] = []
        page = 1
        while True:
            result = self.local_stash.find_studios(
                {
                    "parents": {"value": [str(parent_studio_id)], "modifier": "INCLUDES"},
                },
                {
                    "page": page,
                    "per_page": LOCAL_STUDIOS_PER_PAGE,
                },
                fragment=fragment,
            )
            studios.extend(result)
            if len(result) < LOCAL_STUDIOS_PER_PAGE:
                break
            page += 1
        return studios

    def find_child_tags(self, parent_tag_id: str, fragment: str | None = None):
        tag_filter = {
            "parents": {"value": [parent_tag_id], "modifier": "INCLUDES", "depth": 0},
        }
        if fragment is not None:
            return self.local_stash.find_tags(tag_filter, fragment=fragment)
        try:
            return self.local_stash.find_tags(
                tag_filter,
                fragment="id name stash_ids { stash_id endpoint } children { id }",
            )
        except Exception as exc:
            self.logger.warning(
                f"Failed to query child tag stash_ids ({exc}); falling back to id/name only."
            )
            return self.local_stash.find_tags(
                tag_filter,
                fragment="id name children { id }",
            )

    def get_or_create_tag(self, tag_name: str, create: bool = True) -> Tag | None:
        tag = self.find_tag(tag_name)
        if not tag and create:
            tag = self.local_stash.create_tag({"name": tag_name})
        return tag

    def find_unmatched_scenes_fingerprints_paginated(
        self,
        endpoint: str,
        page: int,
        per_page: int,
        get_count: bool = False,
    ) -> list[Scene] | tuple[int, list[Scene]]:
        """Find local scenes without a stash_id for `endpoint` with file fingerprints."""
        criterion = {
            "stash_id_endpoint": {
                "endpoint": endpoint,
                "modifier": "IS_NULL",
            }
        }
        page_filter = {"page": page, "per_page": per_page}
        if get_count:
            return self.local_stash.find_scenes(
                criterion,
                filter=page_filter,
                fragment=LOCAL_SCENE_FINGERPRINT_FRAGMENT,
                get_count=True,
            )
        return self.local_stash.find_scenes(
            criterion,
            filter=page_filter,
            fragment=LOCAL_SCENE_FINGERPRINT_FRAGMENT,
        )

    def find_all_scenes_updated_for_fingerprints_paginated(
        self, page: int, per_page: int
    ) -> list[Scene]:
        """Find all local scenes newest updated_at first for incremental fingerprint sync."""
        return self.local_stash.find_scenes(
            {},
            filter={
                "page": page,
                "per_page": per_page,
                "sort": "updated_at",
                "direction": "DESC",
            },
            fragment=LOCAL_SCENE_FINGERPRINT_FRAGMENT,
        )

    def find_scenes_by_tag_paginated(
        self, tag_id: str, page: int, per_page: int
    ) -> list[Scene]:
        """Find local scenes carrying exact tag `tag_id`."""
        return self.local_stash.find_scenes(
            {
                "tags": {
                    "value": [tag_id],
                    "modifier": "INCLUDES",
                    "depth": 0,
                }
            },
            filter={"page": page, "per_page": per_page},
            fragment=LOCAL_SCENE_NEEDS_MATCH_FRAGMENT,
        )

    def bulk_update_scene_tags(
        self, scene_ids: list[str], tag_id: str, mode: str
    ) -> None:
        """Apply ADD/REMOVE/SET tag mutation in chunks on the local Stash instance."""
        if not scene_ids:
            return
        for start in range(0, len(scene_ids), LOCAL_SCENES_PER_PAGE):
            chunk = scene_ids[start : start + LOCAL_SCENES_PER_PAGE]
            self.local_stash.call_GQL(
                BULK_SCENE_UPDATE_MUTATION,
                {
                    "input": {
                        "ids": chunk,
                        "tag_ids": {
                            "ids": [tag_id],
                            "mode": mode,
                        },
                    }
                },
            )
