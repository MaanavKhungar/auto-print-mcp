# MCP Printer

The implemented remote deployment option is **Cloud Run + a Mac polling worker**, with OAuth, SQLite and PDFs staying on the Mac. Start with [CLOUD_RUN_SETUP.md](CLOUD_RUN_SETUP.md). The direct Cloudflare setup remains an alternative. The relay’s `/setup` page provides the MCP URL, client ID and OAuth callback registration instructions.


Local Python PDF printing through an existing macOS queue, with a stdio MCP server, CLI, SQLite job tracking, and persistent request deduplication.

## Current implementation

The shared service validates and snapshots a local PDF, reserves a unique request in SQLite, invokes the macOS adapter once, and records the outcome. It never installs drivers or creates printer queues. The adapter wraps existing macOS printing commands. Windows can be added later through the same adapter contract.

The actual `Brother_DCP_L2520D_series` queue has been observed and PDF validation tested against it. Development verification did not submit or cancel any physical jobs.

## Setup and CLI

```sh
cd "/absolute/path/to/auto-print-mcp"
source .venv/bin/activate
```

For a fresh environment, first run:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock.txt -e .
```

Python 3.10+ is required. The official MCP Python SDK is constrained to the v1 series for stdio client interoperability; the exact tested dependency versions are in requirements.lock.txt.

Read-only validation:

```sh
printer list
printer print artifacts/printer-tests/print-test-1.pdf --dry-run
printer jobs
```

The following submits a REAL print job:

```sh
printer print artifacts/printer-tests/print-test-1.pdf --printer Brother_DCP_L2520D_series --request-id my-print-001
```

Repeat the exact request ID, PDF contents and printer selection to retrieve that job without resubmitting it. A different ID intentionally creates a new print. If you omit --request-id, the CLI generates and displays a new ID each invocation, so two such commands print twice.

Use the application job_id returned above:

```sh
printer status APPLICATION_JOB_ID
printer status APPLICATION_JOB_ID --no-refresh
printer cancel APPLICATION_JOB_ID
printer jobs --limit 20 --json
```

Add `--json` after any command for structured results. `--data-dir PATH` must appear before the subcommand; alternatively set MCP_PRINTER_DATA_DIR. CLI and MCP must use the same data directory to share records and deduplication. Without an override both use this editable project's `data/` directory.

## MCP server

Six tools are exposed:

| Tool | Behavior |
| --- | --- |
| list_printers | List configured queues and default |
| validate_pdf | Check a local PDF and queue without printing |
| print_pdf | Submit one copy; request_id is required |
| list_print_jobs | List this service's tracked jobs |
| get_print_job | Read stored job and optionally refresh CUPS status |
| cancel_print_job | Attempt cancellation of a service-owned job |

The server runs locally over stdio. It does not expose HTTP, upload files, or run as a daemon. Your MCP client launches and owns the process. Protocol messages use stdout and logging uses stderr. MCP tool failures carry isError=true plus a structured error or failed/uncertain job record. Print/cancel tools are annotated as actions with physical effects; actual approval behavior belongs to the client.

Use [mcp.json](mcp.json) as the configuration for a local MCP client that supports stdio. It points to this project's actual virtual-environment Python and starts `-m print_service.mcp_server` with the shared data directory. Merge the mcp-printer entry into the client's existing mcpServers configuration; do not overwrite other servers. No client configuration was modified automatically.

The equivalent executable is `printer-mcp`. Start `printer-mcp --read-only` to deny physical print/cancel calls while allowing discovery and validation. A server waiting on stdin is normal; interact through an MCP client rather than typing ordinary text into the process.

Example print_pdf arguments, which physically submit a new job:

```json
{
  "document_path": "/absolute/path/to/auto-print-mcp/artifacts/printer-tests/print-test-1.pdf",
  "printer_id": "Brother_DCP_L2520D_series",
  "request_id": "my-print-001"
}
```

PDF paths refer to files on the Mac running the server. A web/mobile chat attachment or a path on another computer is not automatically available. The server is intended for trusted local clients and inherits the OS user's file/printing access. This stdio implementation is not directly connectable by a cloud-only remote MCP client.

## Deduplication and crash behavior

- A request fingerprint includes PDF byte hash, requested printer selection (including an omitted/default selection), and the fixed copy count of one. Same ID plus different contents or selection returns request_conflict, even if both printer selections resolve to the same queue.
- A repeat returns the same application job ID without consulting a newly changed default printer or submitting again. Source PDF must remain readable and match; use job lookup/history if the original is no longer available.
- An atomic SQLite reservation is committed BEFORE calling CUPS. Independent CLI/MCP processes sharing the database cannot reserve the same ID twice.
- The submitted file is an owned immutable snapshot, avoiding source edits between hashing and submission. Spool directory is created private and snapshots have restrictive permissions.
- Failed requests are retained and replayed without automatic retry. Decide whether to issue a fresh ID only after understanding the failure.
- A timeout or unrecognized successful response is submission_unknown. If the process crashes after reservation but before saving the result, the row may remain submitting. Neither is automatically reclaimed or reissued. Check Print Center before issuing a new request.
- Exactly-once physical printing cannot be guaranteed across CUPS, process crashes, database loss or external printer behavior. Do not erase the database to resolve an uncertain job; that removes deduplication history.

## Job status

Application states include submitting, submitted, active, cancellation_requested, finished, failed and submission_unknown. get_print_job refreshes only jobs with a known native ID. Jobs with no available native history retain their last application state with an explanatory detail.

CUPS lpstat exposes active and completed-history groups; it does not reliably distinguish successful, cancelled and aborted history entries. Consequently finished means present in the completed-history group, NOT proven successful physical output. Disappearance alone does not imply completion. A cancellation command records cancellation_requested; it cannot recall pages already printed. Native jobs submitted outside this service are not imported or cancellable through these tools.

## Retained data and limits

Jobs, request IDs and metadata are saved in `data/jobs.sqlite3`; submitted PDF snapshots are retained under `data/spool/`. There is no automatic retention cleanup yet. These can contain personal document contents; keep the data directory private and out of version control. Tests use temporary isolated databases, not production records.

PDFs must be readable regular files, unencrypted, contain at least one page, and be at most 25 MiB by default. Each new request submits one copy of the whole PDF using queue defaults. Custom copies, page ranges, duplex options, capabilities and Windows implementation remain future increments. Some PDF parser diagnostics may appear on stderr for malformed input.

## Verification

```sh
python -m unittest discover -s tests -v
python scripts/verify_mcp_readonly.py
python -m pip check
```

All 28 tests passed, including actual MCP stdio client/server initialization, discovery and calls; persistence across server restarts; cancellation; changed-request conflicts; concurrent threads; and two independent server processes deduplicating one fake submission. Test servers use test-only fake adapters, never physical printer commands.

The production server was separately verified in --read-only mode against this Mac: all six tools were discovered, the actual queue was listed, the test PDF validated, stored jobs listed, and print_pdf was explicitly denied. No physical print/cancel jobs were sent during development. Logs and structured evidence are under [artifacts/mcp-tracking](artifacts/mcp-tracking/) and [test log](artifacts/mcp-tracking-tests.log).

## Source layout

- [Shared service](print_service/service.py), [models](print_service/models.py), and [SQLite store](print_service/storage.py)
- [Adapter contract](print_service/adapters/base.py) and [macOS adapter](print_service/adapters/macos.py)
- [CLI](print_service/cli.py) and [MCP server](print_service/mcp_server.py)
- [Design brief](PRINT_SERVICE_DESIGN.md)
- [Driver source review](artifacts/source-review/REVIEW.md) and [driver build results](artifacts/macos-build/BUILD_RESULTS.md)

Keep reusable code and artifacts in this directory. Historical driver reports describe their state at generation time; this README records the current application scope.

## Remote HTTPS MCP

The existing stdio connection remains supported. For the authenticated Streamable HTTP endpoint, Cloudflare Tunnel setup, PDF attachment delivery, and connection/revocation commands, see [REMOTE_SETUP.md](REMOTE_SETUP.md). Public routing and client integration require your domain and exact OAuth callback.
