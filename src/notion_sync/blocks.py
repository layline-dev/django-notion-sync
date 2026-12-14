"""Blocks returned by the read API."""

from dataclasses import dataclass
from typing import Any

from notion_sync.exceptions import NotionAPIError

__all__ = ["Block"]


@dataclass(frozen=True)
class Block:
    """A Notion block. `raw` is the block JSON exactly as Notion returned it."""

    id: str
    type: str
    has_children: bool
    raw: dict[str, Any]

    @classmethod
    def from_notion(cls, raw: dict[str, Any]) -> "Block":
        block_id = raw.get("id")
        kind = raw.get("type")
        if not isinstance(block_id, str) or not isinstance(kind, str):
            raise NotionAPIError("Notion returned a block without an id or type.")
        return cls(
            id=block_id,
            type=kind,
            has_children=bool(raw.get("has_children")),
            raw=raw,
        )
