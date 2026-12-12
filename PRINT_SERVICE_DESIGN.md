# Python print service and macOS adapter

## What we want to build

Build a Python service that submits PDF documents to an installed printer, reports printer and job status, and cancels jobs. Start with a macOS adapter and a Brother DCP-L2520D connected to the Mac by USB.

The printer must already work through the normal macOS Print dialog. The service uses the installed driver and operating system print queue; it does not implement a printer driver.

Keep the service independent of the operating system so a Windows adapter or another implementation can be added later without changing the service's public operations. Design those operations for eventual consumption by MCP tools, while keeping MCP-specific code outside this initial implementation.

## Initial scope

Implement two components:

1. A shared Python print service that validates requests, selects an adapter, tracks submissions, and returns structured results.
2. A macOS adapter that discovers installed printer queues, inspects their capabilities, submits PDFs, reads status, and cancels jobs through the macOS printing system.

The initial service is an importable Python package. It does not need a network server to establish or test these behaviors. A small command-line entry point can exercise the same service methods during development.

## Responsibilities

| Shared Python service | macOS adapter |
| --- | --- |
| Validate PDF paths and print options | Discover installed macOS printer queues |
| Resolve a configured printer identifier | Map identifiers to operating system queue names |
| Check requested options against capabilities | Read capabilities advertised by the installed driver |
| Prevent duplicate submissions using request identifiers | Submit a PDF to the operating system print queue |
| Store document and job metadata | Return the operating system job identifier |
| Return consistent results and errors | Read queue and job status and translate native errors |
| Track application job identifiers | Cancel a specific operating system job |

## Public service operations

Expose ordinary Python methods with typed inputs and serializable outputs:

- `list_printers()` returns printer identifiers, display names, and reported availability.
- `get_printer_capabilities(printer_id)` returns supported options and defaults, with unknown values represented explicitly.
- `submit_pdf(request)` validates and submits a local PDF, returning an application job identifier and its submission state.
- `get_job(job_id)` returns stored metadata and the latest available operating system status.
- `cancel_job(job_id)` attempts cancellation and returns the result.

Use explicit printer identifiers rather than depending on the computer's changing default printer. An optional configured default can be resolved by the service before submission.

Example request:

```json
{
  "request_id": "unique-request-123",
  "document_path": "/absolute/path/document.pdf",
  "printer_id": "brother-office",
  "copies": 1,
  "page_ranges": [{"start": 1, "end": 3}],
  "sides": "two-sided-long-edge"
}
```

`document_path` refers to a file already available to the service. A future MCP caller must arrange for the document to be available; a file attached to a chat is not automatically a local file on the print host.

## Adapter contract

Define the adapter as a Python `Protocol` with shared data models:

```python
class PrinterAdapter(Protocol):
    def list_printers(self) -> list[PrinterInfo]: ...
    def get_capabilities(self, printer_id: str) -> PrinterCapabilities: ...
    def submit_pdf(
        self, printer_id: str, path: Path, options: PrintOptions
    ) -> AdapterSubmission: ...
    def get_job_status(self, native_job_id: str) -> AdapterJobStatus: ...
    def cancel_job(self, native_job_id: str) -> CancellationResult: ...
```

An adapter submission includes its native job identifier and queue identifier. These identifiers are opaque to callers. The service issues its own stable job identifier and retains the mapping.

Inject an adapter into the service at startup. Keep macOS commands, output parsing, and native option names inside the macOS adapter. Future adapters must satisfy the same contract; they can advertise different capabilities.

## macOS implementation

Start with Python's built-in `subprocess` module and the installed CUPS command-line tools:

| Purpose | Command |
| --- | --- |
| Discover queues and reported status | `lpstat -p` |
| Inspect driver options | `lpoptions -p QUEUE -l` |
| Submit a PDF | `lp -d QUEUE -n COPIES -- /absolute/path/document.pdf` |
| Inspect jobs | `lpstat` with the appropriate job filters |
| Cancel a specific job | `cancel NATIVE_JOB_ID` |

Use argument lists, absolute executable paths, a controlled output locale, and execution timeouts. Do not interpolate user input into shell commands or use `shell=True`.

Translate shared options into native options only after checking what the queue supports. For example, map duplex selection to the appropriate `sides` option when available. Reject unsupported explicit requests rather than silently ignoring them.

Capture return codes, standard output, and standard error. Parse native job identifiers and normalize results inside the adapter. Keep raw diagnostic details available in local logs without exposing document contents.

If the command-line approach cannot provide adequate structured status or capabilities, evaluate `pycups` behind the same adapter contract. It is an alternative implementation, not a prerequisite for the first version.

## Shared models and errors

Use Pydantic models for requests and results, with JSON serialization and explicit option values. Use `pathlib` for file paths and a PDF parser such as `pypdf` for validation and page counts.

Validate that a document exists, is readable, and is a valid PDF. Check positive copy counts, page ranges within the document, and configured document-size and copy limits. Report password-protected documents that cannot be processed.

Normalize errors such as `document_not_found`, `invalid_pdf`, `printer_not_found`, `unsupported_option`, `submission_failed`, `command_timeout`, and `job_not_found`. Each error should include a readable explanation and whether retrying is appropriate.

Represent unknown status explicitly. A printer accepting jobs is not proof that the physical printer is online. Likewise, successful submission means queued, not physically printed. A job disappearing from the active queue is not sufficient evidence of completion.

## Job tracking and retries

Use SQLite through Python's `sqlite3` module to store application job IDs, request IDs, request fingerprints, printer IDs, native job IDs, timestamps, and normalized states.

Reserve a request ID before invoking the adapter. Reusing it with the same request returns the existing job; reusing it with different input returns a conflict. Avoid submitting the document again on an ordinary caller retry.

A timeout or process crash can occur after the operating system accepts a job but before the service records its native ID. Mark this situation as `submission_unknown` and require reconciliation rather than automatically resubmitting. Do not promise exactly-once physical printing.

Useful normalized states include `submitting`, `queued`, `processing`, `held`, `completed`, `cancelled`, `failed`, `submission_unknown`, and `unknown`. Preserve the native status and reason when available. Cancellation is an attempt; pages already printed cannot be recalled.

## Suggested package structure

```text
print_service/
    models.py
    errors.py
    service.py
    storage.py
    cli.py
    adapters/
        base.py
        macos.py
tests/
    test_service.py
    test_macos_adapter.py
```

Keep service methods independent of terminal output and transport-specific objects. This makes them callable by a future MCP layer without duplicating validation, job tracking, or operating system logic.

## Build sequence and acceptance criteria

1. Verify a one-page PDF prints using the macOS Print dialog with the Brother driver installed.
2. Define the shared models and adapter contract; test service behavior with a fake adapter.
3. Implement discovery, capabilities, and single-copy PDF submission on macOS.
4. Add status reporting, cancellation, and supported print options.
5. Add persistent request deduplication and recovery for uncertain submissions.
6. Test actual printing on the connected Brother printer and document its observed capabilities.

The first version is complete when it can discover the configured printer, submit a valid PDF, return a traceable job ID, report available status, and attempt cancellation. It must reject invalid requests, avoid duplicate submission on normal retries, and distinguish queued jobs from confirmed completion.

Unit tests should cover validation, native command construction and parsing, error mapping, and retry behavior without printing. Physical print tests should be explicitly invoked with a known test PDF. Adding a Windows adapter later should require a new adapter and platform-specific tests, while retaining the shared service contract.

## Reference

[CUPS command-line printing and options](https://www.cups.org/doc/options.html) documents submission, job control, copies, page ranges, and duplex options. Confirm available executables and driver capabilities on the target Mac during implementation.
