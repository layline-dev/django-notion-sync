# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Property updates no longer report success when the response fails to confirm
  the requested page ID. Inline calls raise `NotionUncertainError`, and the
  outbox marks the row `needs_review` instead of retrying automatically.
- A successful page creation response without a usable page ID now raises
  `NotionUncertainError`. The outbox parks the item as `needs_review` even
  with an external ID. Verify in Notion before retrying to avoid duplicates.

## [0.3.0] - 2026-12-18

Reads now go through [notion-core](https://pypi.org/project/notion-core/),
a new dependency (`notion-core>=0.1,<0.2`).

Compatibility: the read API keeps its names, signatures, `Page` and `Block`
objects, settings and `reader()` lifecycle. `api.get_page` still makes one
attempt, and reads still use proxy and certificate settings from the
environment. Writes, the outbox, external ID lookups, reconciliation and
webhooks are unchanged. Code that catches `NotionSyncError`, `NotionAPIError`
or `NotionFatalError` keeps working, but some read failures now raise a
different subclass, or are found before anything is sent; see Breaking.

### Breaking

These apply to reads: `Reader`, `reader()`, the module-level
`iter_block_children`, `iter_property_items` and `query_pages`, and
`api.get_page`.

- When attempts remain, retryable reads honour `Retry-After` up to 30
  seconds, including on 409 and 5xx responses (0.2 used only its own
  backoff there). A longer wait stops automatic retries and raises
  `NotionRetryableError` (`NotionRateLimitError`, its subclass, for a 429
  or 529) with `retry_after` set, where 0.2 slept for any value on a rate
  limit and retried a 409 or 5xx with its own backoff. `retry_after` can be
  `None` when the header is a number too large to represent. `Retry-After`
  must be seconds in ASCII digits, optionally with a decimal fraction, or an
  HTTP date; a date in the past means no wait. To change: catch
  `NotionRetryableError`, not only `NotionRateLimitError`, and inspect
  `retry_after` before scheduling another attempt.
- A retry's wait now counts toward `MIN_REQUEST_INTERVAL_SECONDS`: the
  interval is measured from the end of the failed request, so a retry
  waits for the longer of the two, not their sum (with a 1-second interval
  and a 2-second `Retry-After`, about 2 seconds rather than 3). To change:
  nothing, unless you relied on the extra delay.
- `MAX_READ_ATTEMPTS` and `MIN_REQUEST_INTERVAL_SECONDS` are read when a
  reader opens, not on every request: an open `reader()` session keeps the
  values it opened with, including across `override_settings`. To change:
  open a new reader to pick up a changed setting.
- Arguments are checked before anything is sent, and a refused one raises
  `NotionFatalError` without a status (0.2 sent it and let Notion or the
  JSON encoder fail, often with a 404, a 400 or a `TypeError`). Object IDs
  must be Notion IDs (32 hex digits, dashes optional). Property IDs must be
  passed exactly as Notion returns them, still percent-encoded: do not
  decode or re-encode them. They may contain only characters that are safe
  in a URL path or complete percent escapes, and are refused if they
  contain `/`, `?` or `#`, or are `.` or contain `..` once decoded. No ID
  may contain the target's token. Use a dict or `None` for `filter` and a
  list of dicts or `None` for `sorts`, as declared by the Django API. Their
  contents must be JSON-compatible (dicts, lists, tuples, strings, finite
  numbers, booleans and `None`); tuples are encoded as arrays. Keys that
  are not strings are converted as `json.dumps` converts them, as in 0.2,
  but a mapping whose keys collide once converted (`1` and `"1"`) is
  refused. They are copied when the first batch is requested, not when the
  iterator is created. To change: pass the IDs Notion returns, and do not
  mix keys such as `1` and `"1"` in one mapping. Test fixtures that
  use placeholder IDs such as `"p1"` or `"ds-inbox"` now fail and need
  Notion-shaped IDs (a UUID, for example).
- Settings notion-core refuses raise `NotionFatalError` when a reader opens:
  a `NOTION_VERSION` not shaped like `2025-09-03`, a `TIMEOUT_SECONDS` or
  `MIN_REQUEST_INTERVAL_SECONDS` above 86 400, or a token that is not
  printable ASCII without spaces. To change: correct the setting.
- Every answer is checked before anything in it is used. A page read that
  returns something other than a page, or a page marked incomplete, raises
  `NotionAPIError` (0.2 raised `KeyError` or returned the page). Each list
  must hold only the type its reader returns: blocks from
  `iter_block_children`, property items from `iter_property_items`, pages
  from `query_pages`, which still skips data sources. Any other result
  (including a database or block in a query, which 0.2 skipped, or a
  differently typed object in block children or property items, which 0.2
  yielded) makes the batch malformed: `NotionAPIError`, and nothing of that
  batch is yielded. A `next_cursor` that contains the token or cannot be
  encoded is malformed too and is never sent. To change: nothing for
  answers of the documented shape; otherwise handle `NotionAPIError` as for
  any malformed batch.
- A blocked integration is recognised by `public_api_request_blocked` at
  any status, either as the error `code` or as
  `additional_data.rate_limit_reason`, and raises `NotionFatalError`
  without a retry. Blocked wins over every other reading of the status, so
  a 503 carrying that reason is fatal, not retryable. 0.2 checked only the
  reason and only on a 429 or 529, and otherwise raised by status (for
  example `NotionPermissionError` for a 403 or `NotionRetryableError` for a
  503).
- Transport failures are now split into retryable remote failures and
  fatal local ones. Only a failure on the way to or from Notion is
  retryable (`NotionRetryableError`): a timeout, a refused or dropped
  connection, a read or write error, a remote protocol error or an
  undecodable answer. Anything else raises `NotionFatalError`: a local,
  proxy or protocol failure (for example httpx `ProxyError`,
  `LocalProtocolError` or `UnsupportedProtocol`), a status of 600 or above,
  and any other unexpected exception during a read. 0.2 treated every httpx
  error and those statuses as retryable, and let other exceptions
  propagate. To change: do not rely on retrying these; catch
  `NotionFatalError` and fix the configuration or environment.
- `code` on a read error holds only error codes Notion documents, otherwise
  `None` (0.2 could hold the SDK's placeholder
  `notionhq_client_response_error`). Read error messages no longer include
  Notion's message text. Translated read errors no longer chain to the
  underlying notion-core, SDK or HTTP transport exception (neither as
  `__cause__` nor as `__context__`); a read made while your code handles
  another exception still carries that exception as `__context__`, as
  Python does for any raise. To change: match on the exception class,
  `status` and documented `code` values, not on messages, the placeholder
  or the chained exception.
- The SDK's warnings on the `notion_sync.sdk` logger are no longer emitted
  for reads; each read retry is logged at `INFO` on the `notion_core`
  logger. To change: point alerts or filters for read retries at
  `notion_core`.
- Closing a reader stops its iterators at their next item with
  `NotionReaderClosedError`; 0.2 finished the batch already fetched. A
  failure while closing raises `NotionFatalError` instead of the underlying
  exception. To change: finish iterating before closing, and catch
  `NotionFatalError` around an explicit `close()`.

### Changed

- Reads go through a notion-core reader opened with `NOTION_VERSION`,
  `TIMEOUT_SECONDS`, `MAX_READ_ATTEMPTS` and `MIN_REQUEST_INTERVAL_SECONDS`.
- `NotionRetryableError.retry_after` is set from `Retry-After` on a 409 or
  5xx too (see Breaking for the retries that use it).

## [0.2.1] - 2026-12-17

### Fixed

- Paginated reads now reject incomplete or malformed responses, including
  queries that reach Notion's result limit and responses with missing,
  repeated or inconsistent cursors. The reader raises `NotionAPIError` without
  retrying the invalid batch. Results from earlier valid batches may already
  have been yielded.
- External ID lookups no longer treat an incomplete or malformed response as
  proof that a page does not exist. Affected writes stop with
  `NotionFatalError`, and queued operations are marked `failed` without an
  automatic retry. When several pages match, the oldest still wins.
- Reconciliation now stops on an incomplete or malformed batch, including when
  Notion reports more results without a cursor. The error says how many pages
  were already applied; those changes are kept. `notion_sync_reconcile` names
  the failed target and exits with an error.

## [0.2.0] - 2026-12-13

Additive. Settings, calls and check IDs valid in 0.1.0 keep working.

### Added

- Read sessions: `notion_sync.api.reader(target)` returns a `Reader`, a
  context manager that reads through one client. `Reader.get_page`,
  `iter_block_children` (with `page_size`), `iter_property_items` and
  `query_pages` (with an optional `data_source_id`) follow every cursor. If
  Notion reports more results without a cursor, they raise `NotionAPIError`
  instead of returning a partial list.
- Module-level `iter_block_children`, `iter_property_items` and
  `query_pages`, each a generator with a one-off reader that opens when
  iteration starts.
- `notion_sync.blocks.Block` (`id`, `type`, `has_children`, `raw`).
- `Page.raw_properties`: the page's `properties` JSON as Notion returned it,
  keeping rich-text annotations, links and file expiry times.
- Read retries and pacing: `MAX_READ_ATTEMPTS` (default `1`, no retry) and
  `MIN_REQUEST_INTERVAL_SECONDS` (default `0`). Reader calls retry retryable
  and rate-limited reads, honouring `Retry-After` in seconds or as an HTTP
  date, otherwise backing off with full jitter capped at 30 seconds. A
  blocked integration is never retried.
- `NotionReaderClosedError`, raised when a closed reader is used.
- System check warning `notion_sync.W003`: a mapping uses a target
  configured without a `DATA_SOURCE_ID`.

### Changed

- A target's `DATA_SOURCE_ID` is optional. Reads by page or block ID and
  archiving work without one. Creating, upserting, updating properties,
  queuing those writes, querying and mappings raise `ImproperlyConfigured`
  naming the target. Queued writes raise it when queued, not when sent. A
  `DATA_SOURCE_ID` that is present but blank (usually an unset environment
  variable) still gives warning `W001`, as before.
- `Retry-After` given as an HTTP date is now read; it was ignored before. A
  value that is not a finite number of seconds is ignored.

## [0.1.0] - 2026-11-25

First public release.

### Added

- Writing pages: `notion_sync.api.create_page`, `update_page`, `upsert_page`,
  `archive_page` and `get_page`, taking plain Python values converted by the
  data source's schema.
- File attachments through `NotionFile`, uploaded with Notion's upload API.
- The outbox: `enqueue_create`, `enqueue_update`, `enqueue_upsert` and
  `enqueue_archive`, with backoff, an attempt cap and a guard against
  duplicate pages after a lost response. Rows end as `sent`, `failed`,
  `needs_review` or `skipped`.
- Model sync: `NotionSyncMixin` stores a record's page ID, with
  `sync_to_notion()` and `enqueue_notion_sync()`. A queued sync stores a
  reference and reads values when sent, and a record has at most one pending
  row.
- Declarative mappings: `@notion_sync.register(Model)` with `Out()` and
  `In()` fields, found in each app's `notion_mappings.py`, with `auto_sync`,
  `on_delete = "archive"` and `on_notion_trash` (`"unlink"` or `"delete"`).
- Inbound sync: `In()` fields are written back from Notion. Pages are always
  fetched fresh, older states are skipped, and the save names only `In`
  fields, so it never queues a sync back to Notion.
- A webhook endpoint, `include("notion_sync.urls")`. It checks
  `X-Notion-Signature` against each target's `WEBHOOK_VERIFICATION_TOKEN`,
  routes events by the page's data source, ignores repeated events and events
  older than 48 hours, and acts on `page.created`, `page.properties_updated`,
  `page.moved`, `page.deleted` and `page.undeleted`.
- `WEBHOOK_PROCESSING = "stored"`: events are saved as `WebhookEvent` rows and
  processed later, with backoff and an attempt cap.
- Management commands: `notion_sync_check` (calls Notion to check targets and
  mappings), `notion_sync_drain`, `notion_sync_process_webhooks`,
  `notion_sync_reconcile [--target] [--since | --all]`, `notion_sync_prune`
  (outbox rows and processed webhook events) and `notion_sync_webhook_token`.
- The `celery` extra: tasks `drain_outbox`, `send_outbox_item`,
  `process_webhook_event`, `process_webhook_events` and `reconcile`, with
  `DISPATCH = "celery"` sending each row as soon as it commits.
- Signals `page_synced`, `sync_failed`, `page_changed` and `page_trashed`.
- Admin for the outbox, with a retry action, and a read-only admin for webhook
  events, with a superuser-only page showing the webhook handshake token.
- The `NOTION_SYNC` setting with named targets.
- Django system checks, `notion_sync.E001` to `E004` and `W001` to `W002`, for
  the setting, mapping targets, Celery dispatch and the webhook cache. They
  run offline. A clear `ImproperlyConfigured` at startup when
  `django.contrib.contenttypes` is not installed.
- Type hints: the package ships `py.typed`, and its public modules are fully
  typed and checked with mypy.
- A documented public API and deprecation policy in the README. Each public
  module defines `__all__`.

[Unreleased]: https://github.com/layline-dev/django-notion-sync/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/layline-dev/django-notion-sync/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/layline-dev/django-notion-sync/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/layline-dev/django-notion-sync/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/layline-dev/django-notion-sync/releases/tag/v0.1.0
