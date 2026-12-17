# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

[Unreleased]: https://github.com/layline-dev/django-notion-sync/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/layline-dev/django-notion-sync/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/layline-dev/django-notion-sync/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/layline-dev/django-notion-sync/releases/tag/v0.1.0
