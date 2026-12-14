from abc import ABC, abstractmethod


class StashboxClient(ABC):
    @abstractmethod
    def query_performer_image(self, performer_stash_id):
        pass

    @abstractmethod
    def query_studio_image(self, studio_stash_id):
        pass

    @abstractmethod
    def query_scenes(self, performer_stash_id):
        pass

    @abstractmethod
    def query_scenes_by_studio(self, studio_stash_ids: list[str]):
        pass

    @abstractmethod
    def query_scenes_by_tag(self, tag_id: str, tag_name: str | None = None):
        pass

    @abstractmethod
    def find_studio_children(self, studio_stash_id: str) -> list[dict]:
        pass

    @abstractmethod
    def find_tag_id(self, tag_name: str) -> str | None:
        pass

    def query_scenes_by_performers(self, performer_stash_ids: list[str]) -> dict[str, list[dict]]:
        return {pid: self.query_scenes(pid) or [] for pid in performer_stash_ids}

    def query_scenes_by_tags(self, tags: list[tuple[str, str | None]]) -> list[dict]:
        all_scenes = []
        for tag_id, tag_name in tags:
            scenes = self.query_scenes_by_tag(tag_id, tag_name)
            if scenes:
                all_scenes.extend(scenes)
        return all_scenes
