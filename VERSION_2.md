# MCP Printer — Version 2 plan

Status: planned, not implemented by this document.

## Goal

Extend the existing printer service with configurable printing, image preparation, previews, and predictable status cards. Retain the shared Python service, Windows and macOS adapters, local SQLite job tracking, PDF storage, and Cloud Run polling relay.

## Features

### 1. Quick print

Provide a simple action using a predictable default preset. Inputs remain minimal: document, optional printer selection, and request ID. Return the actual settings used, especially single-sided versus double-sided printing.

Preserve `print_document` compatibility during the transition. Exact public tool names can be finalized during implementation; `quick_print` and `print_with_options` are the working names.

### 2. Print with options

Use the same underlying service as quick print, with validated settings for:

- Single-sided, duplex long-edge, and duplex short-edge printing.
- Portrait, landscape, and automatic orientation.
- Copies and collation.
- All pages, page ranges, individual pages, and odd/even selection.
- Supported paper sizes.
- Actual-size, fit-to-printable-area, and percentage scaling.
- Margin presets or explicit millimetre measurements.
- Pages per sheet and normal/reverse ordering.
- Driver-supported resolution, toner saving, paper types, and paper sources.

Windows and macOS adapters translate this shared options model into their respective printing APIs. Offer only supported settings and combinations; report unsupported requests explicitly rather than silently ignoring them. Do not expose arbitrary shell commands or unrestricted driver arguments.

### 3. Capability discovery

Add `get_print_capabilities` to report the selected printer's supported options and defaults. Distinguish driver-advertised capabilities from verified hardware availability. Do not offer colour or borderless output when unsupported.

### 4. Image printing and document preparation

Accept supported image attachments and convert them into a locally prepared PDF. Support fit, crop-to-fill, centring, explicit dimensions, orientation, and margins.

For existing PDFs, margin and layout changes may require scaling or repositioning fixed page content. Respect the printer's printable-area limits. Keep preparation and validation separate from physical submission.

### 5. Print preview

Add a preview operation showing the prepared document layout, selected settings, page count, and estimated sheet count before submission. Mark sheet counts as estimates and account for copies, duplex, page selection, and pages per sheet.

### 6. Deterministic MCP Apps status cards

Create a reusable coded card resource, rendered from a validated job-status schema. The backend supplies facts; HTML/CSS/JavaScript controls labels, layout, colours, icons, and badges. Do not rely on model-generated Markdown for consistent card formatting.

Use the same status component for quick and configurable printing. Include document name, printer, pages, copies, effective settings, job ID, status, errors, and last-update time as appropriate. Descriptions must come from explicit metadata or be omitted when unavailable.

Use fixed mappings from backend states to user-facing labels. Clearly distinguish submission to the computer's print queue from physical printing. Queue completion alone must not be presented as proof that pages physically printed.

Connect the card to selected tool results through an MCP UI resource. Test actual ChatGPT mobile rendering and provide a structured/text fallback for clients without UI support. ChatGPT controls surrounding narration and host presentation; our component controls its own contents and layout.

### 7. Card status refresh

Provide a read-only Refresh status action using the existing job-status service. Optionally refresh automatically while the card is open, with bounded polling and clear last-update information. Refresh must never resubmit a print job. Background delivery while the card or application is closed is outside this plan.

## Shared correctness requirements

- Both print actions share validation, preparation, submission, job tracking, and deduplication.
- Persist the effective print options with each job and include normalized options in its fingerprint.
- Reusing a request ID with different content, printer selection, or options produces a conflict.
- Preserve safe retry behavior after lost responses, worker disconnects, and relay restarts. A new request ID intentionally means a new print request.
- Keep existing records readable when extending SQLite; define defaults for legacy jobs.
- Preview and printing must use the same prepared content and effective settings to avoid layout differences.
- Test option translation, capability validation, migration, retries, image layout, preview consistency, and card state mappings. Use fake adapters before explicitly authorized physical tests.

## Suggested delivery order

1. Shared options model, capability discovery, adapter mappings, and option-aware job persistence/deduplication.
2. Quick/configurable print surfaces, image preparation, and previews.
3. MCP Apps status cards and read-only refresh, including real mobile-client verification.

This file records the agreed v2 scope. Saving it does not implement the features or change printer settings.
