"""The 0.2.0 read API: read sessions, block and property reads, queries,
read retries and pacing, and targets without a data source."""

import json
import math
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import notion_core
import pytest
from django.core.exceptions import ImproperlyConfigured

from notion_sync import api
from notion_sync.blocks import Block
from notion_sync.client import retry_after_seconds
from notion_sync.conf import get_settings, get_target
from notion_sync.exceptions import (
    NotionAPIError,
    NotionFatalError,
    NotionNotFoundError,
    NotionReaderClosedError,
    NotionRetryableError,
)
from notion_sync.models import OutboxItem
from notion_sync.pages import Page
from tests.fake_notion import error_response
from tests.settings import INBOX_TOKEN, NOTION_SYNC

NO_MORE_BUT_MORE = {"object": "list", "results": [], "has_more": True}
INCOMPLETE = {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}

# Reads go through notion-core, which refuses object IDs that are not UUIDs
# before sending anything. The read tests use UUIDs for the targets' data
# sources and for IDs the fake does not know.
INBOX_DS = "0d5f0c3e-6c39-4c1e-9a8e-3f4b2a1c0d01"
PLAIN_DS = "0d5f0c3e-6c39-4c1e-9a8e-3f4b2a1c0d02"
UNKNOWN_ID = "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
READ_SYNC = {
    **NOTION_SYNC,
    "TARGETS": {
        "inbox": {**NOTION_SYNC["TARGETS"]["inbox"], "DATA_SOURCE_ID": INBOX_DS},
        "plain": {**NOTION_SYNC["TARGETS"]["plain"], "DATA_SOURCE_ID": PLAIN_DS},
    },
}


@pytest.fixture(autouse=True)
def _uuid_data_sources(settings):
    settings.NOTION_SYNC = READ_SYNC


@pytest.fixture
def notion(notion):
    notion.schemas[INBOX_DS] = notion.schemas["ds-inbox"]
    notion.schemas[PLAIN_DS] = notion.schemas["ds-plain"]
    notion.data_source = INBOX_DS
    return notion


def title(content):
    return {"title": [{"type": "text", "text": {"content": content}}]}


@pytest.fixture
def waits(read_clock):
    """Record sleeps instead of sleeping; the clock stands still."""
    return read_clock.slept


def with_settings(settings, **extra):
    settings.NOTION_SYNC = {**READ_SYNC, **extra}


def with_source_less_target(settings, **extra):
    target = {"TOKEN": "pages-token", "EXTERNAL_ID_PROPERTY": "External ID"}
    targets = {**READ_SYNC["TARGETS"], "pages": target}
    settings.NOTION_SYNC = {**READ_SYNC, "TARGETS": targets, **extra}


# --- Block and Page -----------------------------------------------------------


def test_block_keeps_the_raw_json(notion):
    raw = {"object": "block", "id": "b1", "type": "quote", "has_children": True}

    block = Block.from_notion(raw)

    assert block == Block("b1", "quote", True, raw)
    assert block.raw is raw


def test_a_block_without_id_or_type_is_an_api_error():
    with pytest.raises(NotionAPIError):
        Block.from_notion({"type": "paragraph"})
    with pytest.raises(NotionAPIError):
        Block.from_notion({"id": "b1"})


def test_page_keeps_raw_properties(notion):
    raw = notion.add_page({"Name": title("A")})

    page = Page.from_notion(raw)

    assert page.properties == {"Name": "A"}
    assert page.raw_properties == raw["properties"]
    assert page.raw_properties["Name"]["title"][0]["plain_text"] == "A"


def test_page_positional_construction_is_unchanged():
    page = Page("p1", None, None, {}, False, "ds")

    assert page.data_source_id == "ds"
    assert page.raw_properties == {}


# --- Reader lifecycle ---------------------------------------------------------


def test_reader_reads_a_page(notion):
    raw = notion.add_page({"Name": title("A")})

    with api.reader("inbox") as session:
        page = session.get_page(raw["id"])

    assert page.id == raw["id"]
    assert page.properties == {"Name": "A"}


def test_an_exception_in_the_block_propagates_and_closes_the_client(monkeypatch):
    closed = []
    session = api.reader("inbox")
    monkeypatch.setattr(session._client, "close", lambda: closed.append(True))

    with pytest.raises(KeyError), session:
        raise KeyError("boom")

    assert closed == [True]


def test_a_close_failure_does_not_replace_the_blocks_exception(monkeypatch, caplog):
    session = api.reader("inbox")

    def broken_close():
        raise OSError("transport cleanup failed")

    monkeypatch.setattr(session._client, "close", broken_close)

    with pytest.raises(KeyError), session:
        raise KeyError("boom")

    assert "Closing the reader for target 'inbox' failed." in caplog.text


@pytest.mark.parametrize("raised", [KeyboardInterrupt, GeneratorExit, SystemExit])
def test_a_base_exception_close_failure_does_not_replace_the_blocks_one(
    monkeypatch, raised
):
    session = api.reader("inbox")

    def broken_close():
        raise SystemExit("close interrupted")

    monkeypatch.setattr(session._client, "close", broken_close)

    with pytest.raises(raised) as caught, session:
        raise raised("from the block")

    assert str(caught.value) == "from the block"


def test_a_helper_closed_early_keeps_its_generator_exit(notion, monkeypatch):
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.add_block(page["id"])

    def broken_close(self):
        raise KeyboardInterrupt("close interrupted")

    blocks = api.iter_block_children("inbox", page["id"])
    next(blocks)
    monkeypatch.setattr(notion_core.Reader, "close", broken_close)

    blocks.close()  # GeneratorExit is handled by close(); nothing escapes.


def test_a_close_failure_is_raised_when_the_block_succeeded(monkeypatch):
    session = api.reader("inbox")

    def broken_close():
        raise OSError("transport cleanup failed")

    monkeypatch.setattr(session._client, "close", broken_close)

    with pytest.raises(OSError, match="cleanup"), session:
        pass


def test_closing_twice_closes_the_client_once(monkeypatch):
    closed = []
    session = api.reader("inbox")
    monkeypatch.setattr(session._client, "close", lambda: closed.append(True))

    session.close()
    session.close()

    assert closed == [True]


def test_a_closed_reader_refuses_every_call(notion):
    raw = notion.add_page()
    with api.reader("inbox") as session:
        pass

    with pytest.raises(NotionReaderClosedError, match="inbox"):
        session.get_page(raw["id"])
    with pytest.raises(NotionReaderClosedError):
        list(session.iter_block_children(raw["id"]))
    with pytest.raises(NotionReaderClosedError):
        list(session.query_pages())
    with pytest.raises(NotionReaderClosedError), session:
        pass
    assert notion.requests == []


def test_reader_rejects_an_unknown_target():
    with pytest.raises(ImproperlyConfigured, match="nope"):
        api.reader("nope")


# --- Blocks -------------------------------------------------------------------


def test_block_children_follow_every_cursor(notion):
    page = notion.add_page()
    added = [notion.add_block(page["id"]) for _ in range(5)]
    added[1]["has_children"] = True

    with api.reader("inbox") as session:
        blocks = list(session.iter_block_children(page["id"], page_size=2))

    assert [block.id for block in blocks] == [block["id"] for block in added]
    assert [block.has_children for block in blocks] == [
        False,
        True,
        False,
        False,
        False,
    ]
    requests = notion.find("GET", "/children")
    assert len(requests) == 3
    assert all(request.url.params["page_size"] == "2" for request in requests)
    # Each follow-up sends exactly the opaque cursor the previous page returned.
    assert [request.url.params.get("start_cursor") for request in requests] == [
        None,
        *notion.issued_cursors,
    ]


@pytest.mark.parametrize("size", [0, 101, True, "5", 2.0])
def test_block_page_size_must_be_1_to_100(notion, size):
    with api.reader("inbox") as session, pytest.raises(ValueError, match="page_size"):
        list(session.iter_block_children("p1", page_size=size))
    assert notion.requests == []


@pytest.mark.parametrize("cursor", [None, ""])
def test_blocks_more_without_a_cursor_is_an_error(notion, cursor):
    notion.fail_next(
        "GET",
        "/children",
        httpx.Response(200, json={**NO_MORE_BUT_MORE, "next_cursor": cursor}),
    )

    with api.reader("inbox") as session, pytest.raises(NotionAPIError):
        list(session.iter_block_children(UNKNOWN_ID))


# --- Property items -----------------------------------------------------------


def test_property_items_follow_every_cursor(notion):
    page = notion.add_page()
    items = [
        {"object": "property_item", "type": "relation", "relation": {"id": f"r{i}"}}
        for i in range(130)
    ]
    notion.property_items[(page["id"], "rel")] = items

    with api.reader("inbox") as session:
        read = list(session.iter_property_items(page["id"], "rel"))

    assert read == items
    requests = notion.find("GET", "/properties/rel")
    assert [request.url.params.get("start_cursor") for request in requests] == [
        None,
        *notion.issued_cursors,
    ]


def test_a_single_property_item_is_yielded_once(notion):
    page = notion.add_page()
    item = {"object": "property_item", "type": "number", "number": 3}
    notion.property_items[(page["id"], "num")] = item

    with api.reader("inbox") as session:
        assert list(session.iter_property_items(page["id"], "num")) == [item]


def test_a_single_property_item_with_a_complete_status_is_yielded(notion):
    page = notion.add_page()
    item = {
        "object": "property_item",
        "type": "number",
        "number": 3,
        "request_status": {"type": "complete"},
    }
    notion.property_items[(page["id"], "num")] = item

    with api.reader("inbox") as session:
        assert list(session.iter_property_items(page["id"], "num")) == [item]


@pytest.mark.parametrize(
    "body",
    [
        {"object": "error", "results": [], "has_more": False, "next_cursor": None},
        {"results": [], "has_more": False, "request_status": INCOMPLETE},
        {},
        {"object": 5, "results": [], "has_more": False, "next_cursor": None},
        {"object": "property_item", "type": "number", "number": 3}
        | {"request_status": INCOMPLETE},
        ["property_item"],
        "property_item",
    ],
    ids=[
        "error_object_with_list_fields",
        "no_object_with_incomplete_status",
        "empty_mapping",
        "non_string_object",
        "property_item_with_incomplete_status",
        "json_list",
        "json_string",
    ],
)
def test_a_first_property_response_must_be_an_item_or_a_valid_list(notion, body):
    notion.fail_next("GET", "/properties/", httpx.Response(200, json=body))

    with api.reader("inbox") as session:
        got, error = _read_until_error(
            lambda: session.iter_property_items(UNKNOWN_ID, "num")
        )

    assert got == []
    assert type(error) is NotionAPIError
    assert notion.count("GET", "/properties/") == 1


def test_a_property_item_after_pagination_began_is_rejected(notion):
    page = notion.add_page()
    notion.property_items[(page["id"], "rel")] = [
        {"object": "property_item", "type": "relation", "relation": {"id": f"r{i}"}}
        for i in range(150)
    ]
    _change_second_batch(
        notion,
        "/properties/rel",
        lambda body, _: {"object": "property_item", "type": "number", "number": 3},
    )

    with api.reader("inbox") as session:
        got, error = _read_until_error(
            lambda: session.iter_property_items(page["id"], "rel")
        )

    assert len(got) == 100
    assert type(error) is NotionAPIError
    assert notion.count("GET", "/properties/rel") == 2


@pytest.mark.parametrize("cursor", [None, ""])
def test_property_items_more_without_a_cursor_is_an_error(notion, cursor):
    notion.fail_next(
        "GET",
        "/properties/",
        httpx.Response(200, json={**NO_MORE_BUT_MORE, "next_cursor": cursor}),
    )

    with api.reader("inbox") as session, pytest.raises(NotionAPIError):
        list(session.iter_property_items(UNKNOWN_ID, "rel"))


# --- Queries ------------------------------------------------------------------


def test_query_reads_every_page(notion):
    for index in range(130):
        notion.add_page({"Name": title(str(index))})

    with api.reader("inbox") as session:
        found = list(session.query_pages())

    assert len(found) == 130
    requests = notion.find("POST", f"/data_sources/{INBOX_DS}/query")
    sent = [json.loads(request.content).get("start_cursor") for request in requests]
    assert sent == [None, *notion.issued_cursors]


def test_the_query_override_reaches_every_request(notion):
    for _ in range(130):
        notion.add_page(data_source=PLAIN_DS)
    notion.add_page(data_source=INBOX_DS)

    with api.reader("inbox") as session:
        found = list(session.query_pages(data_source_id=PLAIN_DS))

    assert len(found) == 130
    assert notion.count("POST", f"/data_sources/{PLAIN_DS}/query") == 2
    assert notion.count("POST", f"/data_sources/{INBOX_DS}/query") == 0


def test_query_passes_filter_and_sorts(notion):
    notion.add_page({"Name": title("A")})
    query_filter = {"property": "Name", "title": {"equals": "A"}}
    sorts = [{"timestamp": "created_time", "direction": "ascending"}]

    with api.reader("inbox") as session:
        list(session.query_pages(filter=query_filter, sorts=sorts))

    body = notion.last_json("POST", "/query")
    assert body["filter"] == query_filter
    assert body["sorts"] == sorts


@pytest.mark.parametrize("cursor", [None, ""])
def test_query_more_without_a_cursor_is_an_error(notion, cursor):
    notion.fail_next(
        "POST",
        "/query",
        httpx.Response(200, json={**NO_MORE_BUT_MORE, "next_cursor": cursor}),
    )

    with api.reader("inbox") as session, pytest.raises(NotionAPIError):
        list(session.query_pages())


def test_query_skips_data_sources_in_its_results(notion):
    raw = notion.add_page()
    notion.fail_next(
        "POST",
        "/query",
        httpx.Response(
            200,
            json={
                "object": "list",
                "results": [{"object": "data_source", "id": "x"}, raw],
                "has_more": False,
                "next_cursor": None,
            },
        ),
    )

    with api.reader("inbox") as session:
        assert [page.id for page in session.query_pages()] == [raw["id"]]


# --- Module-level helpers ----------------------------------------------------


def test_module_level_helpers_read_through_a_one_off_reader(notion):
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.property_items[(page["id"], "num")] = {"object": "property_item"}

    assert len(list(api.iter_block_children("inbox", page["id"]))) == 1
    assert len(list(api.query_pages("inbox"))) == 1
    assert len(list(api.iter_property_items("inbox", page["id"], "num"))) == 1


def test_module_level_helpers_check_the_target_before_iterating():
    with pytest.raises(ImproperlyConfigured):
        api.iter_block_children("nope", "p1")
    with pytest.raises(ImproperlyConfigured):
        api.query_pages("nope")
    with pytest.raises(ImproperlyConfigured):
        api.iter_property_items("nope", "p1", "x")


def test_a_helper_iterator_opens_no_client_until_iterated(notion, monkeypatch):
    opened = []
    real_init = api.Reader.__init__

    def counting_init(self, target):
        opened.append(target.name)
        real_init(self, target)

    monkeypatch.setattr(api.Reader, "__init__", counting_init)
    page = notion.add_page()
    notion.add_block(page["id"])

    unused = api.iter_block_children("inbox", page["id"])
    assert opened == []

    assert len(list(unused)) == 1
    assert opened == ["inbox"]


def test_a_helper_iterator_closes_its_client_when_closed_early(notion, monkeypatch):
    closed = []
    real_close = api.Reader.close

    def counting_close(self):
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(api.Reader, "close", counting_close)
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.add_block(page["id"])

    blocks = api.iter_block_children("inbox", page["id"])
    next(blocks)
    blocks.close()

    assert closed == [True]


# --- Incomplete and malformed lists -----------------------------------------


def _drop(body, key):
    return {name: value for name, value in body.items() if name != key}


# Each takes the body the fake would send and the cursor the traversal's first
# batch sent (None when changing the first batch), and returns a body Notion
# could send that must not be taken as a complete batch.
BAD_BATCHES = {
    "incomplete_status": lambda body, _: {**body, "request_status": INCOMPLETE},
    "unknown_status_type": lambda body, _: {
        **body,
        "request_status": {"type": "partial"},
    },
    "malformed_status": lambda body, _: {**body, "request_status": "complete"},
    "null_status": lambda body, _: {**body, "request_status": None},
    "status_without_type": lambda body, _: {**body, "request_status": {}},
    "complete_with_incomplete_reason": lambda body, _: {
        **body,
        "request_status": {**INCOMPLETE, "type": "complete"},
    },
    "complete_with_empty_incomplete_reason": lambda body, _: {
        **body,
        "request_status": {"type": "complete", "incomplete_reason": ""},
    },
    "missing_results": lambda body, _: _drop(body, "results"),
    "non_list_results": lambda body, _: {**body, "results": {"x": body["results"]}},
    "missing_has_more": lambda body, _: _drop(body, "has_more"),
    "non_bool_has_more": lambda body, _: {**body, "has_more": int(body["has_more"])},
    "more_without_cursor": lambda body, _: {
        **body,
        "has_more": True,
        "next_cursor": None,
    },
    "more_with_empty_cursor": lambda body, _: {
        **body,
        "has_more": True,
        "next_cursor": "",
    },
    "repeated_cursor": lambda body, first_cursor: {
        **body,
        "has_more": True,
        "next_cursor": first_cursor,
    },
    "terminal_cursor": lambda body, _: {
        **body,
        "has_more": False,
        "next_cursor": "cur_stale",
    },
    "non_mapping_item": lambda body, _: {**body, "results": [*body["results"], "x"]},
    "item_without_object": lambda body, _: {
        **body,
        "results": [*body["results"], {"id": "x"}],
    },
    "not_a_list": lambda body, _: {**body, "object": "error"},
}

KINDS = ["query", "blocks", "property_items"]


def _long_listing(notion, kind):
    """150 results, which the fake sends in two batches: 100, then 50.

    Returns (method, path, read through a session, read through a helper).
    """
    page = notion.add_page()
    if kind == "query":
        for _ in range(149):
            notion.add_page()
        return (
            "POST",
            "/query",
            lambda session: session.query_pages(),
            lambda: api.query_pages("inbox"),
        )
    if kind == "blocks":
        for _ in range(150):
            notion.add_block(page["id"])
        return (
            "GET",
            "/children",
            lambda session: session.iter_block_children(page["id"]),
            lambda: api.iter_block_children("inbox", page["id"]),
        )
    notion.property_items[(page["id"], "rel")] = [
        {"object": "property_item", "type": "relation", "relation": {"id": f"r{i}"}}
        for i in range(150)
    ]
    return (
        "GET",
        "/properties/rel",
        lambda session: session.iter_property_items(page["id"], "rel"),
        lambda: api.iter_property_items("inbox", page["id"], "rel"),
    )


def _change_first_batch(notion, path, name):
    notion.change_next_list(path, lambda body: BAD_BATCHES[name](body, None))


def _change_second_batch(notion, path, change):
    """Send the first batch as is and pass the second through `change`.

    `change` also gets the cursor the first batch sent, so a test never
    depends on cursors the fake issued to anything else.
    """
    first = {}

    def remember(body):
        first["cursor"] = body["next_cursor"]
        return body

    notion.change_next_list(path, remember)
    notion.change_next_list(path, lambda body: change(body, first["cursor"]))


def _read_until_error(read):
    """Collect what the iterator yields, and the error that ended it."""
    got = []
    with pytest.raises(NotionAPIError) as raised:
        for item in read():
            got.append(item)
    return got, raised.value


# A repeated cursor needs an earlier one.
FIRST_BATCH_CASES = [
    pytest.param(kind, name, id=f"{kind}-{name}")
    for kind in KINDS
    for name in BAD_BATCHES
    if name != "repeated_cursor"
]
LATE_BATCH_CASES = [
    pytest.param(kind, name, id=f"{kind}-{name}")
    for kind in KINDS
    for name in BAD_BATCHES
]


@pytest.mark.parametrize(("kind", "name"), FIRST_BATCH_CASES)
def test_a_bad_first_batch_yields_nothing(notion, kind, name):
    method, path, read, _helper = _long_listing(notion, kind)
    _change_first_batch(notion, path, name)

    with api.reader("inbox") as session:
        got, error = _read_until_error(lambda: read(session))

    assert got == []
    assert type(error) is NotionAPIError
    assert notion.count(method, path) == 1


@pytest.mark.parametrize(("kind", "name"), LATE_BATCH_CASES)
def test_a_bad_late_batch_yields_only_the_earlier_batches(notion, kind, name):
    method, path, read, _helper = _long_listing(notion, kind)
    _change_second_batch(notion, path, BAD_BATCHES[name])

    with api.reader("inbox") as session:
        got, error = _read_until_error(lambda: read(session))

    # The error comes while iterating, after the first batch and before any
    # result of the bad one.
    assert len(got) == 100
    assert type(error) is NotionAPIError
    assert notion.count(method, path) == 2


def test_a_cursor_cycle_is_caught_when_it_is_not_adjacent(notion):
    page = notion.add_page()
    for _ in range(6):
        notion.add_block(page["id"])
    cursors = []

    def remember(body):
        cursors.append(body["next_cursor"])
        return body

    notion.change_next_list("/children", remember)
    notion.change_next_list("/children", remember)
    # Cursors A, B, then A again.
    notion.change_next_list(
        "/children",
        lambda body: {**body, "has_more": True, "next_cursor": cursors[0]},
    )

    with api.reader("inbox") as session:
        got, error = _read_until_error(
            lambda: session.iter_block_children(page["id"], page_size=2)
        )

    assert len(set(cursors)) == 2
    assert len(got) == 4  # Two batches; the third contributes nothing.
    assert type(error) is NotionAPIError
    assert notion.count("GET", "/children") == 3


@pytest.mark.parametrize(
    "change",
    [
        lambda body: {**body, "has_more": False, "next_cursor": ""},
        lambda body: {**body, "has_more": True, "next_cursor": 5},
        lambda body: {**body, "results": [*body["results"], {"object": 5}]},
    ],
    ids=["terminal_empty_cursor", "non_string_cursor", "non_string_item_object"],
)
def test_a_query_rejects_other_malformed_batches(notion, change):
    notion.add_page()
    notion.change_next_list("/query", change)

    with api.reader("inbox") as session:
        got, error = _read_until_error(lambda: session.query_pages())

    assert got == []
    assert type(error) is NotionAPIError


@pytest.mark.parametrize("kind", KINDS)
def test_an_absent_request_status_is_accepted(notion, kind):
    _method, _path, read, _helper = _long_listing(notion, kind)

    with api.reader("inbox") as session:
        assert len(list(read(session))) == 150


COMPLETE_STATUSES = [
    pytest.param({"type": "complete"}, id="bare"),
    pytest.param({"type": "complete", "incomplete_reason": None}, id="null_reason"),
    pytest.param({"type": "complete", "incomplete_count": 0}, id="incomplete_count"),
    pytest.param({"type": "complete", "extra_metadata": "future"}, id="extra_field"),
]


@pytest.mark.parametrize("status", COMPLETE_STATUSES)
@pytest.mark.parametrize("kind", KINDS)
def test_a_complete_request_status_is_accepted(notion, kind, status):
    _method, path, read, _helper = _long_listing(notion, kind)
    for _ in range(2):
        notion.change_next_list(path, lambda body: {**body, "request_status": status})

    with api.reader("inbox") as session:
        assert len(list(read(session))) == 150


@pytest.mark.parametrize("kind", KINDS)
def test_a_helper_rejects_a_bad_batch_and_closes_its_reader(notion, monkeypatch, kind):
    closed = []
    real_close = api.Reader.close

    def counting_close(self):
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(api.Reader, "close", counting_close)
    _method, path, _read, helper = _long_listing(notion, kind)
    _change_second_batch(notion, path, BAD_BATCHES["incomplete_status"])

    got, error = _read_until_error(helper)

    assert len(got) == 100
    assert type(error) is NotionAPIError
    assert closed == [True]


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejected_batch_is_not_retried(notion, settings, waits, kind):
    with_settings(settings, MAX_READ_ATTEMPTS=3)
    method, path, read, _helper = _long_listing(notion, kind)
    _change_first_batch(notion, path, "incomplete_status")

    with api.reader("inbox") as session:
        _got, error = _read_until_error(lambda: read(session))

    assert not isinstance(error, NotionRetryableError)
    assert notion.count(method, path) == 1
    assert waits == []


@pytest.mark.parametrize(
    "status",
    [
        {"type": "incomplete", "incomplete_reason": "said-by-provider"},
        {"type": "said-by-provider"},
        {"type": "complete", "incomplete_reason": "said-by-provider"},
    ],
)
def test_a_rejected_batch_names_no_token_or_provider_text(notion, status):
    _method, path, read, _helper = _long_listing(notion, "query")
    notion.change_next_list(
        path,
        lambda body: {
            **body,
            "request_status": {**status, "message": "Provider message text."},
        },
    )

    with api.reader("inbox") as session:
        _got, error = _read_until_error(lambda: read(session))

    for text in (str(error), repr(error), *map(str, error.args)):
        assert "said-by-provider" not in text
        assert "Provider message text" not in text
        assert INBOX_TOKEN not in text


# --- Retries ------------------------------------------------------------------


def test_reads_are_not_retried_by_default(notion, waits):
    notion.fail_next("GET", "/pages/", error_response(503, "service_unavailable"))

    with api.reader("inbox") as session, pytest.raises(NotionRetryableError):
        session.get_page(UNKNOWN_ID)

    assert notion.count("GET", "/pages/") == 1
    assert waits == []


def test_retryable_reads_are_retried_with_jittered_backoff(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=3)
    raw = notion.add_page()
    notion.fail_next(
        "GET", "/pages/", error_response(503, "service_unavailable"), times=2
    )

    with api.reader("inbox") as session:
        assert session.get_page(raw["id"]).id == raw["id"]

    assert notion.count("GET", "/pages/") == 3
    # Full jitter: random (0.5 here) times 1, then 2 seconds.
    assert waits == [0.5, 1.0]


def test_retries_stop_at_max_read_attempts(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    notion.fail_next(
        "GET", "/pages/", error_response(503, "service_unavailable"), times=3
    )

    with api.reader("inbox") as session, pytest.raises(NotionRetryableError):
        session.get_page(UNKNOWN_ID)

    assert notion.count("GET", "/pages/") == 2


def test_the_backoff_is_capped_at_30_seconds(notion, settings, waits, read_clock):
    with_settings(settings, MAX_READ_ATTEMPTS=8)
    read_clock.random = lambda: 1.0
    notion.fail_next(
        "GET", "/pages/", error_response(503, "service_unavailable"), times=8
    )

    with api.reader("inbox") as session, pytest.raises(NotionRetryableError):
        session.get_page(UNKNOWN_ID)

    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_a_rate_limit_waits_for_retry_after(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    raw = notion.add_page()
    notion.fail_next(
        "GET",
        "/pages/",
        error_response(429, "rate_limited", headers={"Retry-After": "7"}),
    )

    with api.reader("inbox") as session:
        session.get_page(raw["id"])

    assert waits == [7.0]


def test_a_blocked_integration_is_never_retried(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=5)
    notion.fail_next(
        "GET",
        "/pages/",
        httpx.Response(
            429,
            json={
                "object": "error",
                "status": 429,
                "code": "rate_limited",
                "message": "Blocked.",
                "additional_data": {"rate_limit_reason": "public_api_request_blocked"},
            },
        ),
    )

    with api.reader("inbox") as session, pytest.raises(NotionFatalError):
        session.get_page(UNKNOWN_ID)

    assert notion.count("GET", "/pages/") == 1
    assert waits == []


def test_a_missing_page_is_not_retried(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=5)

    with api.reader("inbox") as session, pytest.raises(NotionNotFoundError):
        session.get_page(UNKNOWN_ID)

    assert notion.count("GET", "/pages/") == 1


def test_iterators_retry_each_request(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.fail_next("GET", "/children", error_response(502, "bad_gateway"))

    with api.reader("inbox") as session:
        assert len(list(session.iter_block_children(page["id"]))) == 1

    assert notion.count("GET", "/children") == 2


def _read_one_of_each(notion):
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.property_items[(page["id"], "num")] = {"object": "property_item"}
    return {
        "blocks": ("GET", "/children", lambda s: s.iter_block_children(page["id"])),
        "property_items": (
            "GET",
            "/properties/num",
            lambda s: s.iter_property_items(page["id"], "num"),
        ),
        "query": ("POST", "/query", lambda s: s.query_pages()),
    }


@pytest.mark.parametrize("kind", ["blocks", "property_items", "query"])
def test_every_iterator_goes_through_the_retry_path(notion, settings, waits, kind):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    method, path, read = _read_one_of_each(notion)[kind]
    notion.fail_next(method, path, error_response(503, "service_unavailable"))

    with api.reader("inbox") as session:
        assert len(list(read(session))) == 1

    assert notion.count(method, path) == 2
    assert waits == [0.5]


@pytest.mark.parametrize("kind", ["blocks", "property_items", "query"])
def test_every_iterator_is_paced(notion, settings, waits, kind):
    with_settings(settings, MIN_REQUEST_INTERVAL_SECONDS=0.35)
    raw = notion.add_page()
    _method, _path, read = _read_one_of_each(notion)[kind]

    with api.reader("inbox") as session:
        session.get_page(raw["id"])
        list(read(session))

    assert waits == [0.35]


def test_a_rate_limit_with_an_http_date_waits_that_long(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    raw = notion.add_page()
    later = datetime.now(UTC) + timedelta(seconds=20)
    notion.fail_next(
        "GET",
        "/pages/",
        error_response(
            429,
            "rate_limited",
            headers={"Retry-After": format_datetime(later, usegmt=True)},
        ),
    )

    with api.reader("inbox") as session:
        session.get_page(raw["id"])

    [waited] = waits
    assert 15 < waited <= 20


def test_an_infinite_retry_after_falls_back_to_backoff(notion, settings, waits):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    raw = notion.add_page()
    notion.fail_next(
        "GET",
        "/pages/",
        error_response(429, "rate_limited", headers={"Retry-After": "inf"}),
    )

    with api.reader("inbox") as session:
        session.get_page(raw["id"])

    assert waits == [0.5]


class _Headers:
    def __init__(self, value):
        self.headers = {"retry-after": value}


def test_retry_after_accepts_an_http_date():
    later = datetime.now(UTC) + timedelta(seconds=20)

    seconds = retry_after_seconds(_Headers(format_datetime(later, usegmt=True)))

    assert seconds is not None
    assert 15 < seconds <= 20


@pytest.mark.parametrize(
    "value",
    [
        "soon",
        format_datetime(datetime(2000, 1, 1, tzinfo=UTC), usegmt=True),
        "-3",
        "inf",
        "nan",
    ],
)
def test_unusable_retry_after_values_are_ignored(value):
    assert retry_after_seconds(_Headers(value)) is None


# --- Pacing -------------------------------------------------------------------


def test_reads_in_one_reader_are_paced(notion, settings, waits):
    with_settings(settings, MIN_REQUEST_INTERVAL_SECONDS=0.35)
    raw = notion.add_page()

    with api.reader("inbox") as session:
        session.get_page(raw["id"])
        session.get_page(raw["id"])
        session.get_page(raw["id"])

    # The clock stands still, so each read after the first waits the interval.
    assert waits == [0.35, 0.35]


def test_pacing_counts_the_time_already_passed(notion, settings, waits, read_clock):
    with_settings(settings, MIN_REQUEST_INTERVAL_SECONDS=1)
    clock = iter([10.0, 10.25, 11.0])
    read_clock.monotonic = lambda: next(clock)
    raw = notion.add_page()

    with api.reader("inbox") as session:
        session.get_page(raw["id"])  # records 10.0
        session.get_page(raw["id"])  # now 10.25: waits 0.75, then records

    assert waits == [0.75]


def test_no_pacing_by_default(notion, waits):
    raw = notion.add_page()

    with api.reader("inbox") as session:
        session.get_page(raw["id"])
        session.get_page(raw["id"])

    assert waits == []


# --- Settings -----------------------------------------------------------------


def test_read_settings_default_to_the_0_1_behaviour():
    settings = get_settings()

    assert settings.max_read_attempts == 1
    assert settings.min_request_interval_seconds == 0


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("MAX_READ_ATTEMPTS", 0),
        ("MAX_READ_ATTEMPTS", True),
        ("MAX_READ_ATTEMPTS", 1.5),
        ("MIN_REQUEST_INTERVAL_SECONDS", -0.1),
        ("MIN_REQUEST_INTERVAL_SECONDS", "1"),
        ("MIN_REQUEST_INTERVAL_SECONDS", True),
        ("MIN_REQUEST_INTERVAL_SECONDS", math.nan),
        ("MIN_REQUEST_INTERVAL_SECONDS", math.inf),
    ],
)
def test_invalid_read_settings_are_refused(settings, key, value):
    with_settings(settings, **{key: value})

    with pytest.raises(ImproperlyConfigured, match=key):
        get_settings()


def test_a_fractional_interval_is_accepted(settings):
    with_settings(settings, MIN_REQUEST_INTERVAL_SECONDS=0.35)

    assert get_settings().min_request_interval_seconds == 0.35


# --- Targets without a data source -------------------------------------------


@pytest.mark.parametrize("raw", [{}, {"DATA_SOURCE_ID": None}, {"DATA_SOURCE_ID": " "}])
def test_a_target_can_have_no_data_source(settings, raw):
    targets = {"pages": {"TOKEN": "t", **raw}}
    settings.NOTION_SYNC = {"TARGETS": targets}

    assert get_target("pages").data_source_id is None


def test_a_data_source_id_that_is_not_a_string_is_refused(settings):
    settings.NOTION_SYNC = {"TARGETS": {"pages": {"TOKEN": "t", "DATA_SOURCE_ID": 5}}}

    with pytest.raises(ImproperlyConfigured, match="DATA_SOURCE_ID"):
        get_target("pages")


def test_reads_by_id_work_without_a_data_source(notion, settings):
    with_source_less_target(settings)
    raw = notion.add_page()
    notion.add_block(raw["id"])

    with api.reader("pages") as session:
        assert session.get_page(raw["id"]).id == raw["id"]
        assert len(list(session.iter_block_children(raw["id"]))) == 1
        assert len(list(session.query_pages(data_source_id=INBOX_DS))) == 1


def test_a_query_without_any_data_source_names_the_target(notion, settings):
    with_source_less_target(settings)

    with api.reader("pages") as session:
        with pytest.raises(ImproperlyConfigured, match="'pages'"):
            list(session.query_pages())

    assert notion.requests == []


@pytest.mark.parametrize(
    "call",
    [
        lambda: api.create_page("pages", {"Name": "A"}),
        lambda: api.upsert_page("pages", "x-1", {"Name": "A"}),
        lambda: api.enqueue_create("pages", {"Name": "A"}),
        lambda: api.enqueue_upsert("pages", "x-1", {"Name": "A"}),
        lambda: api.update_page("pages", "p1", {"Name": "A"}),
        lambda: api.enqueue_update("pages", "p1", {"Name": "A"}),
    ],
    ids=[
        "create",
        "upsert",
        "enqueue_create",
        "enqueue_upsert",
        "update",
        "enqueue_update",
    ],
)
@pytest.mark.django_db
def test_writes_that_need_a_data_source_name_the_target(notion, settings, call):
    with_source_less_target(settings)

    with pytest.raises(ImproperlyConfigured, match="'pages'"):
        call()

    assert notion.requests == []
    assert OutboxItem.objects.count() == 0


@pytest.mark.django_db
def test_archiving_works_without_a_data_source(notion, settings):
    with_source_less_target(settings)
    raw = notion.add_page()

    api.archive_page("pages", raw["id"])
    item = api.enqueue_archive("pages", raw["id"])

    assert notion.pages[raw["id"]]["in_trash"] is True
    assert item.target == "pages"
