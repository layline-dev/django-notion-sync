"""Finding a page by external ID."""

import logging

import pytest

from notion_sync import pages
from notion_sync.client import NotionClient
from notion_sync.conf import get_target
from notion_sync.exceptions import NotionFatalError
from tests.settings import INBOX_TOKEN

INCOMPLETE = {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}


def incomplete(body):
    return {**body, "request_status": INCOMPLETE}


def text(content):
    return {"rich_text": [{"type": "text", "text": {"content": content}}]}


def find(external_id="order-17"):
    target = get_target("inbox")
    with NotionClient(target) as client:
        return pages.find_by_external_id(target, client, external_id)


def with_id(notion, external_id="order-17", *, created):
    notion.now = created
    return notion.add_page({"External ID": text(external_id)})


def test_a_terminal_empty_result_means_no_page(notion):
    notion.add_page({"External ID": text("order-18")})

    assert find() is None


@pytest.mark.parametrize(
    "status",
    [
        {"type": "complete"},
        {"type": "complete", "incomplete_reason": None},
        {"type": "complete", "incomplete_count": 0},
    ],
    ids=["bare", "null_reason", "incomplete_count"],
)
def test_a_complete_terminal_empty_result_means_no_page(notion, status):
    notion.change_next_list("/query", lambda body: {**body, "request_status": status})

    assert find() is None


def test_the_match_is_returned(notion):
    page = with_id(notion, created="2026-11-22T10:00:00.000Z")

    assert find()["id"] == page["id"]


def test_the_oldest_match_wins_when_more_results_exist(notion, caplog):
    oldest = with_id(notion, created="2026-11-22T09:00:00.000Z")
    with_id(notion, created="2026-11-22T10:00:00.000Z")
    with_id(notion, created="2026-11-22T11:00:00.000Z")

    with caplog.at_level(logging.WARNING, logger="notion_sync"):
        found = find()

    assert found["id"] == oldest["id"]
    assert "more than one page with external ID 'order-17'" in caplog.text
    assert notion.count("POST", "/query") == 1


def test_one_match_with_more_results_is_still_the_oldest(notion, caplog):
    page = with_id(notion, created="2026-11-22T09:00:00.000Z")
    notion.change_next_list(
        "/query", lambda body: {**body, "has_more": True, "next_cursor": "cur_more"}
    )

    with caplog.at_level(logging.WARNING, logger="notion_sync"):
        assert find()["id"] == page["id"]

    assert "more than one page" in caplog.text


def test_an_empty_batch_with_more_results_is_not_absence(notion):
    notion.change_next_list(
        "/query", lambda body: {**body, "has_more": True, "next_cursor": "cur_more"}
    )

    with pytest.raises(NotionFatalError, match="order-17"):
        find()

    assert notion.count("POST", "/query") == 1


@pytest.mark.parametrize("matched", [False, True], ids=["empty", "with_a_match"])
def test_an_incomplete_lookup_is_fatal(notion, matched):
    if matched:
        with_id(notion, created="2026-11-22T09:00:00.000Z")
    notion.change_next_list("/query", incomplete)

    with pytest.raises(NotionFatalError, match="order-17.*as incomplete"):
        find()


@pytest.mark.parametrize(
    "change",
    [
        lambda body: {key: value for key, value in body.items() if key != "results"},
        lambda body: {**body, "results": None},
        lambda body: {**body, "has_more": None},
        lambda body: {**body, "next_cursor": "cur_stale"},
        lambda body: {**body, "has_more": True, "next_cursor": None},
        lambda body: {**body, "request_status": {"type": "partial"}},
        lambda body: {**body, "request_status": "complete"},
        lambda body: {
            **body,
            "request_status": {"type": "complete", "incomplete_reason": "x"},
        },
        lambda body: {**body, "object": "error"},
    ],
    ids=[
        "missing_results",
        "null_results",
        "null_has_more",
        "terminal_cursor",
        "more_without_cursor",
        "unknown_status",
        "unreadable_status",
        "complete_with_incomplete_reason",
        "not_a_list",
    ],
)
def test_a_malformed_lookup_is_fatal(notion, change):
    notion.change_next_list("/query", change)

    with pytest.raises(NotionFatalError, match="order-17"):
        find()


@pytest.mark.parametrize(
    "row",
    [
        {"object": "data_source", "id": "ds-other"},
        {"object": "page"},
        {"object": "page", "id": ""},
        {"object": "page", "id": 5},
        {"id": "p1"},
        "p1",
    ],
    ids=[
        "data_source",
        "page_without_id",
        "page_with_empty_id",
        "page_with_non_string_id",
        "no_object",
        "text",
    ],
)
@pytest.mark.parametrize("position", ["first", "second"])
def test_a_match_that_is_not_a_usable_page_is_fatal(notion, row, position):
    with_id(notion, created="2026-11-22T09:00:00.000Z")

    def insert(body):
        valid = body["results"]
        rows = [row, *valid] if position == "first" else [*valid, row]
        return {**body, "results": rows}

    notion.change_next_list("/query", insert)

    with pytest.raises(NotionFatalError, match="order-17") as raised:
        find()

    if isinstance(row, dict) and "object" in row:
        assert "Notion returned a match that is not a usable page." in str(raised.value)


def test_a_rejected_lookup_names_no_token_or_provider_text(notion):
    notion.change_next_list(
        "/query",
        lambda body: {
            **body,
            "request_status": {
                "type": "incomplete",
                "incomplete_reason": "said-by-provider",
                "message": "Provider message text.",
            },
        },
    )

    with pytest.raises(NotionFatalError) as raised:
        find()

    for message in (str(raised.value), repr(raised.value)):
        assert "said-by-provider" not in message
        assert "Provider message text" not in message
        assert INBOX_TOKEN not in message
