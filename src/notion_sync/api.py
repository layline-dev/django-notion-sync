"""The public functions.

The inline functions call Notion now and raise on failure. The `enqueue_*`
functions store an outbox row and return at once; `notion_sync_drain` sends it.

`reader()` opens a read session: one client for many reads, with the read
retries and pacing set by `MAX_READ_ATTEMPTS` and
`MIN_REQUEST_INTERVAL_SECONDS`.
"""

import logging
import random
import time
from collections.abc import Callable, Generator, Iterator, Mapping
from functools import partial
from types import TracebackType
from typing import Any

from notion_sync import outbox, pages
from notion_sync.blocks import Block
from notion_sync.client import NotionClient
from notion_sync.conf import Target, get_settings, get_target, require_data_source
from notion_sync.exceptions import (
    NotionReaderClosedError,
    NotionRetryableError,
    NotionValidationError,
)
from notion_sync.models import OutboxItem
from notion_sync.pages import Page
from notion_sync.pagination import check_list, check_request_status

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

# The longest wait between two read attempts when Notion sends no Retry-After.
MAX_BACKOFF_SECONDS = 30.0

logger = logging.getLogger(__name__)

# Seams for tests, so retries and pacing run without real sleeps.
_sleep: Callable[[float], None] = time.sleep
_monotonic: Callable[[], float] = time.monotonic
_random: Callable[[], float] = random.random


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
        self._client = NotionClient(target)
        self._closed = False
        self._last_request: float | None = None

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
        self._client.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise NotionReaderClosedError(
                f"The reader for target {self.target.name!r} is closed."
            )

    def _pace(self, interval: float) -> None:
        if interval and self._last_request is not None:
            wait = interval - (_monotonic() - self._last_request)
            if wait > 0:
                _sleep(wait)

    def _read(self, call: Callable[[], Any]) -> dict[str, Any]:
        """Send one read, retrying what Notion says can be retried."""
        self._ensure_open()
        settings = get_settings()
        attempt = 1
        while True:
            self._pace(settings.min_request_interval_seconds)
            try:
                result: dict[str, Any] = call()
                return result
            except NotionRetryableError as error:
                # NotionRateLimitError is a NotionRetryableError. A blocked
                # integration is raised as NotionFatalError and never reaches
                # this branch.
                if attempt >= settings.max_read_attempts:
                    raise
                if error.retry_after is not None:
                    _sleep(error.retry_after)
                else:
                    cap = min(MAX_BACKOFF_SECONDS, 2.0 ** (attempt - 1))
                    _sleep(cap * _random())
                attempt += 1
            finally:
                self._last_request = _monotonic()

    def get_page(self, page_id: str) -> Page:
        """Fetch a page, with its property values as plain Python."""
        return Page.from_notion(self._read(lambda: self._client.retrieve_page(page_id)))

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
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            response = self._read(
                partial(
                    self._client.list_block_children,
                    block_id,
                    page_size=page_size,
                    start_cursor=cursor,
                )
            )
            results, cursor = check_list(response, seen)
            for raw in results:
                yield Block.from_notion(raw)
            if cursor is None:
                return

    def iter_property_items(
        self, page_id: str, property_id: str
    ) -> Iterator[dict[str, Any]]:
        """Yield the full value of one page property as Notion's property items.

        A page response holds at most 25 relation references, people or
        inline mentions per property; this reads all of them. A property that
        is not paginated yields its single property item.
        """
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            response = self._read(
                partial(
                    self._client.retrieve_property_item,
                    page_id,
                    property_id,
                    start_cursor=cursor,
                )
            )
            # Only the first response can be a single item, and only one that
            # says it is a property item. Anything else, including a list that
            # started earlier, must pass as a list.
            if (
                cursor is None
                and isinstance(response, Mapping)
                and response.get("object") == "property_item"
            ):
                if "request_status" in response:
                    check_request_status(response["request_status"])
                yield response
                return
            results, cursor = check_list(response, seen)
            yield from results
            if cursor is None:
                return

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
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            response = self._read(
                partial(
                    self._client.query_data_source,
                    source,
                    filter=filter,
                    sorts=sorts,
                    start_cursor=cursor,
                )
            )
            results, cursor = check_list(response, seen)
            for raw in results:
                if raw["object"] == "page":
                    yield Page.from_notion(raw)
            if cursor is None:
                return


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
    """Fetch a page, with its property values as plain Python."""
    config = get_target(target)
    with NotionClient(config) as client:
        return pages.retrieve(client, page_id)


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
