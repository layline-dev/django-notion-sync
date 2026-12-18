"""The public functions.

The inline functions call Notion now and raise on failure. The `enqueue_*`
functions store an outbox row and return at once; `notion_sync_drain` sends it.

`reader()` opens a read session: one client for many reads, with the read
retries and pacing set by `MAX_READ_ATTEMPTS` and
`MIN_REQUEST_INTERVAL_SECONDS`. Reads go through notion-core (see `reading`).
"""

import logging
from collections.abc import Callable, Generator, Iterator
from functools import partial
from types import TracebackType
from typing import Any

from notion_sync import outbox, pages, reading
from notion_sync.blocks import Block
from notion_sync.client import NotionClient
from notion_sync.conf import Target, get_target, require_data_source
from notion_sync.exceptions import NotionValidationError
from notion_sync.models import OutboxItem
from notion_sync.pages import Page

__all__ = [
    "Reader",
    "archive_page",
    "create_page",
    "enqueue_archive",
    "enqueue_create",
    "enqueue_update",
    "enqueue_upsert",
    "get_page",
    "iter_block_children",
    "iter_property_items",
    "query_pages",
    "reader",
    "update_page",
    "upsert_page",
]

logger = logging.getLogger(__name__)


def _check_properties(properties: object) -> None:
    if not isinstance(properties, dict):
        raise NotionValidationError("Properties must be a dict of name to value.")


class Reader:
    """A read session: one client for many reads.

    Pacing and retries are shared by every call made through it. Create one
    with `reader()` and use it as a context manager. A reader is not safe to
    share between threads; give each thread its own.
    """

    def __init__(self, target: Target) -> None:
        self.target = target
        self._client = reading.open_reader(target)
        self._closed = False

    def __enter__(self) -> "Reader":
        self._ensure_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        # Returning None never suppresses an exception raised in the block.
        if exc_type is None:
            self.close()
            return
        # The block raised: a failure while closing must not replace it, even
        # a BaseException such as KeyboardInterrupt; the block's exception
        # still propagates because this returns None.
        try:
            self.close()
        except BaseException:
            logger.warning(
                "Closing the reader for target %r failed.",
                self.target.name,
                exc_info=True,
            )

    def close(self) -> None:
        """Close the client. Closing again does nothing."""
        if self._closed:
            return
        self._closed = True
        reading.call(self.target, self._client.close)

    def _ensure_open(self) -> None:
        if self._closed:
            raise reading.closed_error(self.target)

    def get_page(self, page_id: str) -> Page:
        """Fetch a page, with its property values as plain Python."""
        self._ensure_open()
        raw = reading.call(self.target, partial(self._client.get_page, page_id))
        return Page.from_notion(raw)

    def iter_block_children(
        self, block_id: str, *, page_size: int = 100
    ) -> Iterator[Block]:
        """Yield the direct children of a block or page, following every cursor.

        It does not recurse; read the children of a block whose
        `has_children` is true with another call.
        """
        if (
            not isinstance(page_size, int)
            or isinstance(page_size, bool)
            or not 1 <= page_size <= 100
        ):
            raise ValueError("page_size must be an integer from 1 to 100.")
        self._ensure_open()
        start = partial(self._client.iter_block_children, block_id, page_size=page_size)
        for raw in reading.iterate(self.target, start):
            yield Block.from_notion(raw)

    def iter_property_items(
        self, page_id: str, property_id: str
    ) -> Iterator[dict[str, Any]]:
        """Yield the full value of one page property as Notion's property items.

        A page response holds at most 25 relation references, people or
        inline mentions per property; this reads all of them. A property that
        is not paginated yields its single property item.
        """
        self._ensure_open()
        start = partial(self._client.iter_property_items, page_id, property_id)
        yield from reading.iterate(self.target, start)

    def query_pages(
        self,
        *,
        filter: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
        data_source_id: str | None = None,
    ) -> Iterator[Page]:
        """Yield every page of a data source query, following every cursor.

        `data_source_id` defaults to the target's own data source.
        """
        source = data_source_id or require_data_source(self.target)
        self._ensure_open()
        start = partial(self._client.query_pages, source, filter=filter, sorts=sorts)
        for raw in reading.iterate(self.target, start):
            yield Page.from_notion(raw)


def reader(target: str) -> Reader:
    """Open a read session for a target. Use it as a context manager."""
    return Reader(get_target(target))


def _one_off(
    target: str, read: Callable[[Reader], Iterator[Any]]
) -> Generator[Any, None, None]:
    # Check the target now, but open the client only when iteration starts,
    # so an iterator that is never used holds nothing.
    config = get_target(target)

    def items() -> Generator[Any, None, None]:
        with Reader(config) as session:
            yield from read(session)

    return items()


def iter_block_children(
    target: str, block_id: str, *, page_size: int = 100
) -> Generator[Block, None, None]:
    """Yield a block's children through a one-off reader.

    Calls made this way are not paced against each other; use `reader()` for
    many reads.
    """
    return _one_off(
        target,
        lambda session: session.iter_block_children(block_id, page_size=page_size),
    )


def iter_property_items(
    target: str, page_id: str, property_id: str
) -> Generator[dict[str, Any], None, None]:
    """Yield one property's full value through a one-off reader."""
    return _one_off(
        target, lambda session: session.iter_property_items(page_id, property_id)
    )


def query_pages(
    target: str,
    *,
    filter: dict[str, Any] | None = None,
    sorts: list[dict[str, Any]] | None = None,
    data_source_id: str | None = None,
) -> Generator[Page, None, None]:
    """Yield every page of a data source query through a one-off reader."""
    return _one_off(
        target,
        lambda session: session.query_pages(
            filter=filter, sorts=sorts, data_source_id=data_source_id
        ),
    )


def create_page(
    target: str, properties: dict[str, Any], *, external_id: str | None = None
) -> Page:
    """Create a page in the target and return it."""
    _check_properties(properties)
    config = get_target(target)
    with NotionClient(config) as client:
        page = pages.create(config, client, properties, external_id)
    pages.send_page_synced(config, "create", page)
    return page


def update_page(target: str, page_id: str, properties: dict[str, Any]) -> Page:
    """Set the given properties on a page and return the page."""
    _check_properties(properties)
    config = get_target(target)
    with NotionClient(config) as client:
        page = pages.update(config, client, page_id, properties)
    pages.send_page_synced(config, "update", page)
    return page


def upsert_page(target: str, external_id: str, properties: dict[str, Any]) -> Page:
    """Update the page with this external ID, or create it if there is none.

    Notion's query can lag a few seconds behind a write, so two upserts of a
    new external ID in quick succession can create two pages.
    """
    _check_properties(properties)
    config = get_target(target)
    with NotionClient(config) as client:
        page = pages.upsert(config, client, external_id, properties)
    pages.send_page_synced(config, "upsert", page)
    return page


def archive_page(target: str, page_id: str) -> None:
    """Move a page to the trash in Notion."""
    config = get_target(target)
    with NotionClient(config) as client:
        page = pages.archive(config, client, page_id)
    pages.send_page_synced(config, "archive", page)


def get_page(target: str, page_id: str) -> Page:
    """Fetch a page, with its property values as plain Python.

    One attempt, whatever `MAX_READ_ATTEMPTS` says.
    """
    config = get_target(target)
    raw = reading.read_once(config, lambda source: source.get_page(page_id))
    return Page.from_notion(raw)


def enqueue_create(
    target: str, properties: dict[str, Any], *, external_id: str | None = None
) -> OutboxItem:
    """Queue a page creation. Returns the `OutboxItem`."""
    return outbox.enqueue("create", target, properties, external_id=external_id)


def enqueue_update(target: str, page_id: str, properties: dict[str, Any]) -> OutboxItem:
    """Queue a property update. Returns the `OutboxItem`."""
    return outbox.enqueue("update", target, properties, page_id=page_id)


def enqueue_upsert(
    target: str, external_id: str, properties: dict[str, Any]
) -> OutboxItem:
    """Queue an upsert by external ID. Returns the `OutboxItem`."""
    return outbox.enqueue("upsert", target, properties, external_id=external_id)


def enqueue_archive(target: str, page_id: str) -> OutboxItem:
    """Queue moving a page to the trash. Returns the `OutboxItem`."""
    return outbox.enqueue("archive", target, {}, page_id=page_id)
