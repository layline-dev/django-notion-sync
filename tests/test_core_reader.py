"""The read API over notion-core (0.3.0).

Each kind of notion-core read failure becomes the package's exception, for a
single read and while iterating, keeping status, code and Retry-After and
never carrying notion-core's `ReadError`, the token or Notion's message text.
The SDK and notion-core run for real against the fake Notion.
"""

import json
import traceback

import httpx
import notion_core
import pytest
from django.core.exceptions import ImproperlyConfigured
from notion_core import ReadError

from notion_sync import api, reading
from notion_sync.conf import get_target
from notion_sync.exceptions import (
    NotionAPIError,
    NotionFatalError,
    NotionNotFoundError,
    NotionPermissionError,
    NotionRateLimitError,
    NotionReaderClosedError,
    NotionRequestValidationError,
    NotionRetryableError,
)
from tests.settings import INBOX_TOKEN, NOTION_SYNC

# notion-core sends only UUIDs as object IDs.
INBOX_DS = "5b0e8f1c-2d3a-4b5c-8d6e-7f8091a2b3c4"
UNKNOWN_ID = "9c8b7a6d-5e4f-4321-8fed-cba987654321"
PROVIDER_TEXT = "Provider message text"


@pytest.fixture(autouse=True)
def _inbox_with_a_uuid_data_source(settings):
    with_settings(settings)


@pytest.fixture
def notion(notion):
    notion.schemas[INBOX_DS] = notion.schemas["ds-inbox"]
    notion.data_source = INBOX_DS
    return notion


def with_settings(settings, **extra):
    inbox = {**NOTION_SYNC["TARGETS"]["inbox"], "DATA_SOURCE_ID": INBOX_DS}
    targets = {**NOTION_SYNC["TARGETS"], "inbox": inbox}
    settings.NOTION_SYNC = {**NOTION_SYNC, "TARGETS": targets, **extra}


def notion_error(status, code, *, headers=None, **extra):
    """An error answer whose message quotes provider text and the token."""
    body = {
        "object": "error",
        "status": status,
        "code": code,
        "message": f"{PROVIDER_TEXT}: {INBOX_TOKEN}",
        **extra,
    }
    return httpx.Response(status, json=body, headers=headers)


def listing(**fields):
    return httpx.Response(
        200,
        json={
            "object": "list",
            "results": [],
            "has_more": False,
            "next_cursor": None,
            **fields,
        },
    )


INCOMPLETE = {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}
BLOCKED = {"rate_limit_reason": "public_api_request_blocked"}


def assert_clean(error):
    """No ReadError, token or provider text anywhere in the error."""
    assert not isinstance(error, ReadError)
    assert error.__cause__ is None
    assert error.__context__ is None
    shown = "".join(traceback.format_exception(error))
    for text in (shown, str(error), repr(error), *map(str, error.args)):
        assert "ReadError" not in text
        assert PROVIDER_TEXT not in text
        assert INBOX_TOKEN not in text


# (notion-core kind, answer to a single read, answer to a list read,
#  exception class, status, code, retry_after)
KIND_CASES = [
    pytest.param(
        "limited",
        lambda: notion_error(429, "rate_limited", headers={"Retry-After": "45"}),
        None,
        NotionRateLimitError,
        429,
        "rate_limited",
        45.0,
        id="limited-429",
    ),
    pytest.param(
        "limited",
        lambda: notion_error(529, "service_unavailable"),
        None,
        NotionRateLimitError,
        529,
        "service_unavailable",
        None,
        id="limited-529",
    ),
    pytest.param(
        "transient",
        lambda: notion_error(503, "service_unavailable", headers={"Retry-After": "2"}),
        None,
        NotionRetryableError,
        503,
        "service_unavailable",
        2.0,
        id="transient-503",
    ),
    pytest.param(
        "transient",
        lambda: notion_error(409, "conflict_error"),
        None,
        NotionRetryableError,
        409,
        "conflict_error",
        None,
        id="transient-409",
    ),
    pytest.param(
        "transient",
        lambda: httpx.ConnectError(f"refused {INBOX_TOKEN}"),
        None,
        NotionRetryableError,
        None,
        None,
        None,
        id="transient-connect",
    ),
    pytest.param(
        "denied",
        lambda: notion_error(401, "unauthorized"),
        None,
        NotionPermissionError,
        401,
        "unauthorized",
        None,
        id="denied-401",
    ),
    pytest.param(
        "denied",
        lambda: notion_error(403, "restricted_resource"),
        None,
        NotionPermissionError,
        403,
        "restricted_resource",
        None,
        id="denied-403",
    ),
    pytest.param(
        "missing",
        lambda: notion_error(404, "object_not_found"),
        None,
        NotionNotFoundError,
        404,
        "object_not_found",
        None,
        id="missing-404",
    ),
    pytest.param(
        "invalid",
        lambda: notion_error(400, "validation_error"),
        None,
        NotionRequestValidationError,
        400,
        "validation_error",
        None,
        id="invalid-400",
    ),
    pytest.param(
        "blocked",
        lambda: notion_error(429, "rate_limited", additional_data=BLOCKED),
        None,
        NotionFatalError,
        429,
        "rate_limited",
        None,
        id="blocked-reason",
    ),
    pytest.param(
        "blocked",
        lambda: notion_error(403, "public_api_request_blocked"),
        None,
        NotionFatalError,
        403,
        "public_api_request_blocked",
        None,
        id="blocked-code",
    ),
    pytest.param(
        # Blocked wins over transient: a 503 is otherwise retryable.
        "blocked",
        lambda: notion_error(503, "service_unavailable", additional_data=BLOCKED),
        None,
        NotionFatalError,
        503,
        "service_unavailable",
        None,
        id="blocked-reason-503",
    ),
    pytest.param(
        "fatal",
        lambda: notion_error(400, "invalid_json"),
        None,
        NotionFatalError,
        400,
        "invalid_json",
        None,
        id="fatal-400",
    ),
    pytest.param(
        "fatal",
        lambda: notion_error(418, f"teapot {INBOX_TOKEN}"),
        None,
        NotionFatalError,
        418,
        None,
        None,
        id="fatal-undocumented-code",
    ),
    pytest.param(
        "fatal",
        lambda: httpx.UnsupportedProtocol(f"no scheme {INBOX_TOKEN}"),
        None,
        NotionFatalError,
        None,
        None,
        None,
        id="fatal-unsupported-protocol",
    ),
    pytest.param(
        "incomplete",
        lambda: httpx.Response(
            200, json={"object": "page", "request_status": INCOMPLETE}
        ),
        lambda: listing(request_status=INCOMPLETE),
        NotionAPIError,
        None,
        None,
        None,
        id="incomplete",
    ),
    pytest.param(
        "malformed",
        lambda: httpx.Response(200, json={"object": "list", "message": PROVIDER_TEXT}),
        lambda: listing(object="error", message=PROVIDER_TEXT),
        NotionAPIError,
        None,
        None,
        None,
        id="malformed",
    ),
]

KIND_ARGS = ("kind", "single", "listed", "cls", "status", "code", "retry_after")


@pytest.mark.parametrize(KIND_ARGS, KIND_CASES)
def test_each_kind_raises_its_class_on_a_single_read(
    notion, read_clock, kind, single, listed, cls, status, code, retry_after
):
    notion.fail_next("GET", "/pages/", single())

    with api.reader("inbox") as session, pytest.raises(NotionAPIError) as raised:
        session.get_page(UNKNOWN_ID)

    error = raised.value
    assert type(error) is cls
    assert (error.status, error.code, error.retry_after) == (status, code, retry_after)
    assert_clean(error)
    assert notion.count("GET", "/pages/") == 1
    assert read_clock.slept == []


@pytest.mark.parametrize(KIND_ARGS, KIND_CASES)
def test_each_kind_raises_its_class_while_iterating(
    notion, read_clock, kind, single, listed, cls, status, code, retry_after
):
    page = notion.add_page()
    first = notion.add_block(page["id"])
    notion.add_block(page["id"])

    with api.reader("inbox") as session:
        blocks = session.iter_block_children(page["id"], page_size=1)
        assert next(blocks).id == first["id"]
        # The second batch is read on the next advance, and fails there.
        notion.fail_next("GET", "/children", (listed or single)())
        with pytest.raises(NotionAPIError) as raised:
            next(blocks)

    error = raised.value
    assert type(error) is cls
    assert (error.status, error.code, error.retry_after) == (status, code, retry_after)
    assert_clean(error)
    assert notion.count("GET", "/children") == 2


@pytest.mark.parametrize(KIND_ARGS, KIND_CASES)
def test_each_kind_raises_its_class_through_a_helper(
    notion, read_clock, kind, single, listed, cls, status, code, retry_after
):
    notion.fail_next("POST", "/query", (listed or single)())

    with pytest.raises(NotionAPIError) as raised:
        list(api.query_pages("inbox"))

    error = raised.value
    assert type(error) is cls
    assert (error.status, error.code, error.retry_after) == (status, code, retry_after)
    assert_clean(error)


@pytest.mark.parametrize(KIND_ARGS, KIND_CASES)
def test_each_kind_raises_its_class_from_api_get_page(
    notion, kind, single, listed, cls, status, code, retry_after
):
    notion.fail_next("GET", "/pages/", single())

    with pytest.raises(NotionAPIError) as raised:
        api.get_page("inbox", UNKNOWN_ID)

    error = raised.value
    assert type(error) is cls
    assert (error.status, error.code, error.retry_after) == (status, code, retry_after)
    assert_clean(error)


# --- invalid without a status: a value notion-core refused -----------------


@pytest.mark.parametrize(
    "read",
    [
        lambda s: s.get_page("p1"),
        lambda s: list(s.iter_block_children(f"{UNKNOWN_ID}/../x")),
        lambda s: list(s.iter_property_items(UNKNOWN_ID, "a/b")),
        lambda s: list(s.iter_property_items(UNKNOWN_ID, "%2E%2E")),
        lambda s: list(s.query_pages(data_source_id="ds-inbox")),
        lambda s: list(s.query_pages(filter={"property": {"a", "set"}})),
        lambda s: list(s.query_pages(filter={1: "a", "1": "b"})),
        lambda s: s.get_page(INBOX_TOKEN),
    ],
    ids=[
        "page-id",
        "block-id-path",
        "property-id-slash",
        "property-id-dots",
        "data-source-id",
        "filter-not-json",
        "filter-keys-collide",
        "id-is-the-token",
    ],
)
def test_a_value_notion_core_refuses_is_fatal_and_sends_nothing(notion, read):
    with api.reader("inbox") as session, pytest.raises(NotionAPIError) as raised:
        read(session)

    error = raised.value
    assert type(error) is NotionFatalError
    assert (error.status, error.code, error.retry_after) == (None, None, None)
    assert_clean(error)
    assert notion.requests == []


def test_a_bad_page_size_is_still_a_value_error_before_anything_else(notion):
    with api.reader("inbox") as session, pytest.raises(ValueError, match="page_size"):
        next(session.iter_block_children("not-an-id", page_size=0))

    assert notion.requests == []


def test_a_setting_notion_core_refuses_is_fatal_when_the_reader_opens(notion, settings):
    with_settings(settings, NOTION_VERSION="latest")

    with pytest.raises(NotionFatalError, match="notion_version") as raised:
        api.reader("inbox")

    assert raised.value.status is None
    assert_clean(raised.value)
    assert notion.requests == []


def test_filter_keys_that_are_not_strings_are_sent_as_json_strings(notion):
    # As 0.2 sent them: json.dumps turns 7 into "7".
    notion.add_page()
    since = {"on_or_after": "2020-01-01T00:00:00.000Z"}
    query_filter = {"timestamp": "last_edited_time", "last_edited_time": since, 7: "x"}

    with api.reader("inbox") as session:
        assert len(list(session.query_pages(filter=query_filter))) == 1

    sent = notion.last_json("POST", "/query")["filter"]
    assert sent == {
        "timestamp": "last_edited_time",
        "last_edited_time": since,
        "7": "x",
    }


def test_query_arguments_are_copied_when_the_first_batch_is_requested(notion):
    for _ in range(101):  # Two batches of up to 100.
        notion.add_page()
    since = {"on_or_after": "2020-01-01T00:00:00.000Z"}
    query_filter = {"timestamp": "last_edited_time", "last_edited_time": since}
    sorts = [{"timestamp": "created_time", "direction": "ascending"}]

    with api.reader("inbox") as session:
        pages = session.query_pages(filter=query_filter, sorts=sorts)
        # Not yet copied: the Django generator has not started.
        since["on_or_after"] = "2020-02-01T00:00:00.000Z"
        sorts[0]["direction"] = "descending"
        first = next(pages)
        # Copied at the first advance: later changes are not sent.
        since["on_or_after"] = "2099-01-01T00:00:00.000Z"
        sorts[0]["direction"] = "ascending"
        rest = list(pages)

    assert len([first, *rest]) == 101
    sent = [json.loads(request.content) for request in notion.find("POST", "/query")]
    assert len(sent) == 2
    for body in sent:
        assert body["filter"] == {
            "timestamp": "last_edited_time",
            "last_edited_time": {"on_or_after": "2020-02-01T00:00:00.000Z"},
        }
        assert body["sorts"] == [
            {"timestamp": "created_time", "direction": "descending"}
        ]


# --- Item types: each list holds only its endpoint's type -----------------


def _listing_with_an_item(notion, endpoint, item_type):
    """A two-item listing whose only batch also holds an `item_type` object.

    Returns (method, path, read through a session, read through a helper).
    """
    page = notion.add_page()
    if endpoint == "blocks":
        notion.add_block(page["id"])
        method, path = "GET", "/children"
        read = (
            lambda s: s.iter_block_children(page["id"]),
            lambda: api.iter_block_children("inbox", page["id"]),
        )
    elif endpoint == "property_items":
        notion.property_items[(page["id"], "rel")] = [
            {"object": "property_item", "type": "relation", "relation": {"id": "r"}}
        ] * 2
        method, path = "GET", "/properties/rel"
        read = (
            lambda s: s.iter_property_items(page["id"], "rel"),
            lambda: api.iter_property_items("inbox", page["id"], "rel"),
        )
    else:
        notion.add_page()
        method, path = "POST", "/query"
        read = (lambda s: s.query_pages(), lambda: api.query_pages("inbox"))
    other = {"object": item_type, "id": UNKNOWN_ID}
    notion.change_next_list(
        path, lambda body: {**body, "results": [*body["results"], other]}
    )
    return method, path, *read


WRONG_ITEM_CASES = [
    pytest.param("blocks", "page", id="blocks-page"),
    pytest.param("blocks", "property_item", id="blocks-property_item"),
    pytest.param("property_items", "block", id="property_items-block"),
    pytest.param("property_items", "page", id="property_items-page"),
    pytest.param("query", "database", id="query-database"),
    pytest.param("query", "block", id="query-block"),
]


@pytest.mark.parametrize(("endpoint", "item_type"), WRONG_ITEM_CASES)
@pytest.mark.parametrize("via", ["session", "helper"])
def test_a_list_item_of_another_type_is_malformed(notion, endpoint, item_type, via):
    method, path, in_session, helper = _listing_with_an_item(
        notion, endpoint, item_type
    )
    got = []

    with pytest.raises(NotionAPIError) as raised:
        if via == "session":
            with api.reader("inbox") as session:
                got.extend(in_session(session))
        else:
            got.extend(helper())

    # notion-core's "malformed": nothing of the batch is yielded.
    assert got == []
    assert type(raised.value) is NotionAPIError
    assert_clean(raised.value)
    assert notion.count(method, path) == 1


def test_a_query_still_skips_data_sources_in_its_results(notion):
    raw = notion.add_page()
    other = {"object": "data_source", "id": UNKNOWN_ID}
    notion.change_next_list(
        "/query", lambda body: {**body, "results": [other, *body["results"]]}
    )

    assert [page.id for page in api.query_pages("inbox")] == [raw["id"]]


def test_a_kind_notion_core_adds_later_is_fatal():
    error = ReadError("unheard_of", "A new kind.", status=599)  # type: ignore[arg-type]

    translated = reading.translate(error, get_target("inbox"))

    assert type(translated) is NotionFatalError
    assert translated.status == 599


# --- closed -----------------------------------------------------------------


def test_closing_during_iteration_stops_at_the_next_advance(notion):
    page = notion.add_page()
    for _ in range(3):
        notion.add_block(page["id"])

    with api.reader("inbox") as session:
        blocks = session.iter_block_children(page["id"])
        next(blocks)
        session.close()
        with pytest.raises(NotionReaderClosedError, match="'inbox'") as raised:
            next(blocks)

    assert raised.value.__context__ is None
    assert notion.count("GET", "/children") == 1


def test_a_single_property_item_then_close_raises_closed(notion):
    page = notion.add_page()
    notion.property_items[(page["id"], "num")] = {"object": "property_item"}

    with api.reader("inbox") as session:
        items = session.iter_property_items(page["id"], "num")
        next(items)
        session.close()
        with pytest.raises(NotionReaderClosedError):
            next(items)


def test_a_failure_while_closing_is_fatal(notion, monkeypatch):
    session = api.reader("inbox")

    def broken_close(self):
        raise OSError(f"cleanup failed {INBOX_TOKEN}")

    monkeypatch.setattr(httpx.Client, "close", broken_close)

    with pytest.raises(NotionFatalError, match="OSError") as raised:
        session.close()

    assert_clean(raised.value)


def test_a_helper_closed_early_closes_its_notion_core_reader(notion, monkeypatch):
    closed = []
    real_close = notion_core.Reader.close

    def counting_close(self):
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(notion_core.Reader, "close", counting_close)
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.add_block(page["id"])

    blocks = api.iter_block_children("inbox", page["id"])
    next(blocks)
    blocks.close()

    assert closed == [True]


# --- Retries, settings and transport ---------------------------------------


def test_a_retry_after_up_to_30_seconds_is_waited_for(notion, settings, read_clock):
    with_settings(settings, MAX_READ_ATTEMPTS=2)
    raw = notion.add_page()
    notion.fail_next(
        "GET",
        "/pages/",
        notion_error(429, "rate_limited", headers={"Retry-After": "30"}),
    )

    with api.reader("inbox") as session:
        assert session.get_page(raw["id"]).id == raw["id"]

    assert read_clock.slept == [30.0]


def test_a_retry_after_over_30_seconds_raises_with_retry_after(
    notion, settings, read_clock
):
    with_settings(settings, MAX_READ_ATTEMPTS=5)
    notion.fail_next(
        "GET",
        "/pages/",
        notion_error(429, "rate_limited", headers={"Retry-After": "31"}),
    )

    with api.reader("inbox") as session, pytest.raises(NotionRateLimitError) as raised:
        session.get_page(UNKNOWN_ID)

    assert raised.value.retry_after == 31.0
    assert notion.count("GET", "/pages/") == 1
    assert read_clock.slept == []


@pytest.mark.parametrize(
    ("status", "code", "cls"),
    [
        (409, "conflict_error", NotionRetryableError),
        (429, "rate_limited", NotionRateLimitError),
        (503, "service_unavailable", NotionRetryableError),
        (529, "service_unavailable", NotionRateLimitError),
    ],
)
def test_a_long_retry_after_raises_the_retryable_class_for_its_status(
    notion, settings, read_clock, status, code, cls
):
    # Only 429 and 529 are rate limits; a 409 or 5xx keeps its own class.
    with_settings(settings, MAX_READ_ATTEMPTS=5)
    notion.fail_next(
        "GET", "/pages/", notion_error(status, code, headers={"Retry-After": "45"})
    )

    with api.reader("inbox") as session, pytest.raises(NotionRetryableError) as raised:
        session.get_page(UNKNOWN_ID)

    error = raised.value
    assert type(error) is cls
    assert (error.status, error.code, error.retry_after) == (status, code, 45.0)
    assert_clean(error)
    assert notion.count("GET", "/pages/") == 1
    assert read_clock.slept == []


@pytest.mark.parametrize(
    ("headers", "slept"),
    [
        # The 2 s wait already exceeds the 1 s interval: no pacing sleep.
        ({"Retry-After": "2"}, [2.0]),
        # A 0.5 s backoff (cap 1 s, jitter 0.5) is topped up to the interval.
        ({}, [0.5, 0.5]),
    ],
    ids=["retry-after", "backoff"],
)
def test_a_retry_wait_counts_toward_the_request_interval(
    notion, settings, read_clock, headers, slept
):
    with_settings(settings, MAX_READ_ATTEMPTS=2, MIN_REQUEST_INTERVAL_SECONDS=1)
    read_clock.advancing = True
    raw = notion.add_page()
    notion.fail_next(
        "GET", "/pages/", notion_error(503, "service_unavailable", headers=headers)
    )

    with api.reader("inbox") as session:
        assert session.get_page(raw["id"]).id == raw["id"]

    assert read_clock.slept == slept
    assert notion.count("GET", "/pages/") == 2


def test_an_open_reader_keeps_the_read_settings_it_opened_with(
    notion, settings, read_clock
):
    with_settings(settings, MAX_READ_ATTEMPTS=1)
    raw = notion.add_page()
    retryable = notion_error(503, "service_unavailable")

    with api.reader("inbox") as session:
        with_settings(settings, MAX_READ_ATTEMPTS=3)
        notion.fail_next("GET", "/pages/", retryable)
        with pytest.raises(NotionRetryableError):
            session.get_page(raw["id"])
    assert notion.count("GET", "/pages/") == 1

    # A reader opened after the change uses it.
    notion.fail_next("GET", "/pages/", retryable)
    with api.reader("inbox") as session:
        assert session.get_page(raw["id"]).id == raw["id"]
    assert notion.count("GET", "/pages/") == 3


def test_a_read_inside_an_application_handler_chains_only_to_that_exception(
    notion, read_clock
):
    notion.fail_next(
        "GET", "/pages/", httpx.ConnectError(f"refused {INBOX_TOKEN}"), times=1
    )
    application_error = LookupError("the application's own failure")

    with api.reader("inbox") as session, pytest.raises(NotionAPIError) as raised:
        try:
            raise application_error
        except LookupError:
            session.get_page(UNKNOWN_ID)

    error = raised.value
    assert type(error) is NotionRetryableError
    assert error.__cause__ is None
    assert error.__context__ is application_error
    chain: list[BaseException | None] = [error]
    seen: set[int] = set()
    while chain:
        link = chain.pop()
        if link is None or id(link) in seen:
            continue
        seen.add(id(link))
        assert not isinstance(link, (ReadError, httpx.HTTPError))
        assert INBOX_TOKEN not in str(link)
        chain.extend((link.__cause__, link.__context__))
    assert seen == {id(error), id(application_error)}


def test_api_get_page_makes_one_attempt_whatever_the_setting(
    notion, settings, read_clock
):
    with_settings(settings, MAX_READ_ATTEMPTS=4)
    notion.fail_next(
        "GET", "/pages/", notion_error(503, "service_unavailable"), times=2
    )

    with pytest.raises(NotionRetryableError):
        api.get_page("inbox", UNKNOWN_ID)

    assert notion.count("GET", "/pages/") == 1
    assert read_clock.slept == []


def _record_open_reader(monkeypatch):
    opened = []
    real_open = notion_core.open_reader

    def recording_open(**options):
        opened.append(options)
        return real_open(**options)

    monkeypatch.setattr(notion_core, "open_reader", recording_open)
    return opened


def test_the_read_settings_and_trust_env_reach_notion_core(
    notion, settings, monkeypatch
):
    with_settings(
        settings,
        NOTION_VERSION="2026-01-15",
        TIMEOUT_SECONDS=12,
        MAX_READ_ATTEMPTS=4,
        MIN_REQUEST_INTERVAL_SECONDS=0.35,
    )
    opened = _record_open_reader(monkeypatch)
    raw = notion.add_page()

    with api.reader("inbox") as session:
        session.get_page(raw["id"])
    api.get_page("inbox", raw["id"])

    expected = {
        "token": INBOX_TOKEN,
        "notion_version": "2026-01-15",
        "timeout_seconds": 12,
        "max_attempts": 4,
        "min_interval_seconds": 0.35,
        "trust_env": True,
    }
    assert opened == [expected, {**expected, "max_attempts": 1}]
    for request in notion.find("GET", "/pages/"):
        assert request.headers["Notion-Version"] == "2026-01-15"
        assert request.headers["Authorization"] == f"Bearer {INBOX_TOKEN}"


def test_the_environment_is_read_for_proxies(notion, monkeypatch):
    # As with the SDK's default client in 0.2, httpx builds a proxy transport
    # from the environment. The fake Notion still answers the request.
    proxies = []
    real_init = httpx.HTTPTransport.__init__

    def recording_init(self, *args, **kwargs):
        proxies.append(kwargs.get("proxy"))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.HTTPTransport, "__init__", recording_init)
    for scheme in ("HTTP", "HTTPS", "ALL", "NO"):
        for name in (f"{scheme}_PROXY", f"{scheme.lower()}_proxy"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    raw = notion.add_page()

    with api.reader("inbox") as session:
        session.get_page(raw["id"])

    assert [str(proxy.url) for proxy in proxies if proxy is not None] == [
        "http://proxy.invalid:3128"
    ]


def test_a_cursor_holding_the_token_is_not_followed(notion):
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.change_next_list(
        "/children",
        lambda body: {**body, "has_more": True, "next_cursor": f"cur_{INBOX_TOKEN}"},
    )

    with api.reader("inbox") as session, pytest.raises(NotionAPIError) as raised:
        list(session.iter_block_children(page["id"]))

    assert type(raised.value) is NotionAPIError
    assert_clean(raised.value)
    assert notion.count("GET", "/children") == 1


def test_reads_never_touch_the_write_client(notion, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the read API used NotionClient")

    monkeypatch.setattr(api.NotionClient, "__init__", refuse)
    page = notion.add_page()
    notion.add_block(page["id"])
    notion.property_items[(page["id"], "num")] = {"object": "property_item"}

    with api.reader("inbox") as session:
        session.get_page(page["id"])
        list(session.iter_block_children(page["id"]))
        list(session.iter_property_items(page["id"], "num"))
        list(session.query_pages())
    api.get_page("inbox", page["id"])
    list(api.iter_block_children("inbox", page["id"]))


def test_a_query_without_a_data_source_still_raises_improperly_configured(
    notion, settings
):
    settings.NOTION_SYNC = {"TARGETS": {"pages": {"TOKEN": "pages-token"}}}

    with api.reader("pages") as session, pytest.raises(ImproperlyConfigured):
        next(session.query_pages())

    assert notion.requests == []
