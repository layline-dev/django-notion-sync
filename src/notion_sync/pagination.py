"""Checking each batch of a paginated Notion list before any result is used.

Notion can end a list early. A query that reaches a match limit says so in
`request_status` and may still report `has_more: false`, so a list is only
complete when every batch passes these checks. Callers check a batch before
they yield, filter or apply any of its results: a caller that checked later
could take a partial list for the whole one, and treat a page that was only
left out as missing.

Messages never quote the response, so text from Notion cannot reach a log,
an outbox row or a command's output through them.
"""

from collections.abc import Mapping
from typing import Any

from notion_sync.exceptions import NotionAPIError

COMPLETE = "complete"
INCOMPLETE = "incomplete"


def check_list(
    response: object,
    seen: set[str],
    error: type[NotionAPIError] = NotionAPIError,
) -> tuple[list[Any], str | None]:
    """Return a batch's results and the next cursor, or None after the last batch.

    `seen` holds the cursors already returned in this traversal; the new
    cursor is added to it. Raises `error` unless the batch is a well-formed
    list that Notion reports as complete.
    """
    if not isinstance(response, Mapping) or response.get("object") != "list":
        raise error("Notion's response is not a list.")
    # An absent status is accepted: responses without the field must keep
    # working.
    if "request_status" in response:
        check_request_status(response["request_status"], error)
    results = response.get("results")
    if not isinstance(results, list):
        raise error("Notion's list response has no list of results.")
    for item in results:
        if not isinstance(item, Mapping) or not isinstance(item.get("object"), str):
            raise error("Notion's list response holds a result that is not an object.")
    has_more = response.get("has_more")
    if not isinstance(has_more, bool):
        raise error("Notion's list response does not say if there are more results.")
    cursor = response.get("next_cursor")
    if not has_more:
        if cursor is not None:
            raise error("Notion said there are no more results but sent a next_cursor.")
        return results, None
    if not isinstance(cursor, str) or not cursor:
        raise error("Notion said there are more results but sent no next_cursor.")
    # Following a cursor already followed would read the same results again,
    # and with a cycle, never stop.
    if cursor in seen:
        raise error("Notion sent a next_cursor it had already sent.")
    seen.add(cursor)
    return results, cursor


def check_request_status(
    status: object, error: type[NotionAPIError] = NotionAPIError
) -> None:
    if not isinstance(status, Mapping):
        raise error("Notion's response has an unreadable request_status.")
    kind = status.get("type")
    if kind == INCOMPLETE:
        raise error("Notion reported the response as incomplete.")
    if kind != COMPLETE:
        raise error("Notion's response has an unknown request_status.")
    # A complete status that still gives a reason for being incomplete
    # contradicts itself, so neither half can be trusted. Other fields are
    # left alone, so metadata Notion adds later does not fail every read.
    if status.get("incomplete_reason") is not None:
        raise error("Notion's response is reported both complete and incomplete.")
