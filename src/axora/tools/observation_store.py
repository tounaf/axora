import time
import uuid
from typing import Any


class ObservationStore:
    """Short-lived store of query_data record sets.

    Lets the agent reference a previous query result by id (e.g. in
    render_view) instead of copying every row through the LLM context.
    Entries expire after `ttl_seconds` and the store is bounded.
    """

    def __init__(self, ttl_seconds: float = 600.0, max_entries: int = 200) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._entries: dict[str, dict[str, Any]] = {}

    def put(self, entity: str, records: list[dict[str, Any]],
            query: dict[str, Any] | None = None) -> str:
        self._prune()
        obs_id = f"obs-{uuid.uuid4().hex[:12]}"
        self._entries[obs_id] = {
            "entity": entity,
            "records": records,
            "query": query,
            "created_at": time.monotonic(),
        }
        if len(self._entries) > self._max:
            oldest = min(self._entries, key=lambda k: self._entries[k]["created_at"])
            self._entries.pop(oldest, None)
        return obs_id

    def get(self, observation_id: str) -> dict[str, Any] | None:
        self._prune()
        entry = self._entries.get(observation_id)
        if entry is None:
            return None
        return {
            "entity": entry["entity"],
            "records": entry["records"],
            "query": entry.get("query"),
        }

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, entry in self._entries.items()
            if now - entry["created_at"] > self._ttl
        ]
        for key in expired:
            self._entries.pop(key, None)


default_observation_store = ObservationStore()
