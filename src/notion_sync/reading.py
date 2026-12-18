"""The read transport: a notion-core reader behind the read API.

`api.Reader`, the module-level read helpers and `api.get_page` read through a
reader from notion-core, opened with the NOTION_SYNC read settings. Its
`ReadError` is turned into this package's exceptions here. Writes, external ID
lookups and inbound sync still go through `client.NotionClient`.
"""

from collections.abc import Callable, Iterator
from typing import Any, TypeVar

import notion_core
from notion_core import ReadError

from notion_sync.conf import Target, get_settings
from notion_sync.exceptions import (
    NotionAPIError,
    NotionFatalError,
    NotionNotFoundError,
    NotionPermissionError,
    NotionRateLimitError,
    NotionReaderClosedError,
    NotionRequestValidationError,
    NotionRetryableError,
    NotionSyncError,
)

T = TypeVar("T")

# Up to 0.2, reads went through the Notion SDK's default httpx client, which
# reads proxy and certificate settings from the environment. notion-core
# ignores them unless asked to, so it is asked to.
TRUST_ENV = True

# The exception for each kind of notion-core read failure. "invalid" and
# "closed" are handled in `translate`.
ERRORS: dict[str, type[NotionAPIError]] = {
    "limited": NotionRateLimitError,
    "transient": NotionRetryableError,
    "denied": NotionPermissionError,
    "missing": NotionNotFoundError,
    "blocked": NotionFatalError,
    "fatal": NotionFatalError,
    # An answer that cannot be trusted as complete, as in 0.2.1.
    "incomplete": NotionAPIError,
    "malformed": NotionAPIError,
}


def closed_error(target: Target) -> NotionReaderClosedError:
    return NotionReaderClosedError(f"The reader for target {target.name!r} is closed.")


def translate(error: ReadError, target: Target) -> NotionSyncError:
    """The package exception for a notion-core `ReadError`.

    The message is notion-core's, which never holds the token or Notion's
    message text. Status, code and Retry-After are kept.
    """
    if error.kind == "closed":
        return closed_error(target)
    if error.kind == "invalid" and error.status is not None:
        # Notion answered 400 validation_error.
        cls: type[NotionAPIError] = NotionRequestValidationError
    else:
        # "invalid" without a status is a value notion-core refused before
        # sending, one this package let through: sending it again fails again.
        # A kind added to notion-core later is fatal until mapped here.
        cls = ERRORS.get(error.kind, NotionFatalError)
    return cls(
        str(error),
        status=error.status,
        code=error.code,
        retry_after=error.retry_after,
    )


def call(target: Target, read: Callable[[], T]) -> T:
    """Run `read`, raising any `ReadError` as the package's exception.

    The translated exception is raised outside the handler, so it neither
    chains to nor carries the `ReadError` as its context.
    """
    try:
        return read()
    except ReadError as error:
        failure = error
    raise translate(failure, target)


def iterate(
    target: Target, start: Callable[[], Iterator[dict[str, Any]]]
) -> Iterator[dict[str, Any]]:
    """Yield what notion-core's iterator yields, translating each failure.

    notion-core checks its arguments when `start` is called and reads the
    next batch while advancing; both can fail.
    """
    items = call(target, start)
    try:
        while True:
            item = call(target, lambda: next(items, None))
            if item is None:
                return
            yield item
    finally:
        close = getattr(items, "close", None)
        if close is not None:
            close()


def open_reader(
    target: Target, *, max_attempts: int | None = None
) -> notion_core.Reader:
    """A notion-core reader for the target, with the NOTION_SYNC read settings.

    `max_attempts` defaults to `MAX_READ_ATTEMPTS`. Nothing is sent until the
    first read.
    """
    settings = get_settings()
    attempts = settings.max_read_attempts if max_attempts is None else max_attempts
    return call(
        target,
        lambda: notion_core.open_reader(
            token=target.token,
            notion_version=settings.notion_version,
            timeout_seconds=settings.timeout_seconds,
            max_attempts=attempts,
            min_interval_seconds=settings.min_request_interval_seconds,
            trust_env=TRUST_ENV,
        ),
    )


def read_once(target: Target, read: Callable[[notion_core.Reader], T]) -> T:
    """Run `read` on a one-off reader with a single attempt, then close it.

    If `read` fails, a failure while closing is logged by notion-core and the
    read's error is raised.
    """
    source = open_reader(target, max_attempts=1)

    def run() -> T:
        with source:
            return read(source)

    return call(target, run)
