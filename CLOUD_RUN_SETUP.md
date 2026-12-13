# Cloud Run relay and Mac polling worker

This is the selected deployment. Cloudflare/domain setup in REMOTE_SETUP.md is an alternative, not required here. No Firestore, cloud PDF bucket, inbound Mac port, or WebSocket is required.

## Architecture

```text
ChatGPT/browser -> HTTPS Cloud Run -> bounded in-memory request mailbox
                                          ^
                  Mac polls /worker/poll every 3 seconds
                                          |
                  local OAuth + Streamable HTTP MCP ASGI app
                                          |
                           SQLite + PDFs + macOS adapter
                                          |
                  POST /worker/results -> original HTTP response
```

The cloud forwards allowlisted HTTP paths and selected headers/body without interpreting tools or passwords. OAuth login, PKCE, tokens, scope checks, PDF downloads and print tools all run on the Mac. OAuth grants and registered callbacks stay in the existing local SQLite database. No local HTTP listener is started: the worker invokes the ASGI app in process. The existing stdio CLI/server still work.

Cloud endpoints `/worker/poll` and `/worker/results` use a separate high-entropy bearer token. This token is local in `data/worker-token` (0600) and in Google Secret Manager. Public MCP bearer tokens are forwarded only to the Mac; they never authenticate worker endpoints. The relay terminates HTTPS, so it can see requests transiently. Secret Manager stores the worker credential; it is not a jobs database.

## Delivery and failure contract

- One intended Cloud Run instance, one Python server process; concurrency 80 allows waiting browser/MCP calls, polls and result posts to overlap. Do not launch multiple uvicorn workers or split traffic between revisions.
- The Mac polls every 3 seconds when idle. It drains available work immediately, up to 8 concurrent local requests. Cloud-side presence expires after 12 seconds without a poll. Worker network errors back off up to 15 seconds.
- Mailbox: maximum 32 pending requests, 50-second response deadline, 64 KiB inbound body limit and 32 KiB local response limit. Uploaded files travel as URL references, not embedded bytes.
- A poll claims a request once using a random lease. There is no automatic redispatch of a leased request. A lost poll response can cause a timeout; it cannot cause a blind second print.
- Results are retried briefly; an unknown/expired lease returns 410. Cloud-side receipts are temporary. The Mac's print reservation remains durable.
- The Mac worker takes an exclusive lock for its data directory, preventing two local workers from using the same state. Use one worker/data directory for this printer.
- No recent worker: 503. Full mailbox: 429. Missing result: 504. Errors instruct callers to check status or reuse the SAME print `request_id`. A timeout is not proof that printing did not occur.
- Cloud Run restarts/deployments erase the mailbox. Rare overlapping instances can receive different requests/polls, causing failures/timeouts. `max=1` reduces this; it does not guarantee singleton ownership. Such failures are part of the accepted design. Local SQLite prevents duplicate submission only when the same request ID, content and printer selection are reused.
- The Mac must be awake and online when printing. No offline backlog is promised. Attachment URLs can expire; reattach if necessary. Files/print history remain on the Mac, retained until explicitly cleaned.
- GET/SSE on `/mcp` is intentionally unsupported (405). The local server uses stateless Streamable HTTP with JSON responses. Clients must support this transport. Responses (not physical page completion) are returned within the relay deadline.

## Prepare locally

From this directory:

```sh
.venv/bin/python -m pip install -e .
.venv/bin/python -m print_service.remote_server init
.venv/bin/python -m print_service.mac_worker init-token
```

`init` privately prompts for a unique printer password of at least 16 characters; it may rotate an existing password, invalidating grants after worker restart. Skip it if a suitable `data/remote-config.json` already exists. `init-token` refuses to overwrite an existing worker token. Never paste either password or token into chat, shell arguments or Git. Git, Docker and cloud-upload exclusions protect local data and artifacts. No credentials are bundled in the container.

## Deploy when your Google project is ready

These commands create billable resources. They are documented, not run by the implementation. Replace the project and region values first. Cloud credits can cover eligible usage, but build/artifact storage, polling requests, compute, Secret Manager and logs may incur charges. An idle worker polls roughly 28,800 times daily; this is not zero traffic. Budget alerts are not spending caps.

```sh
export PRINTER_PROJECT='YOUR_PROJECT_ID'
export PRINTER_REGION='asia-south1'
export PRINTER_SERVICE='mcp-printer'
export PRINTER_SA="mcp-printer-relay@${PRINTER_PROJECT}.iam.gserviceaccount.com"

gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com --project "$PRINTER_PROJECT"

gcloud iam service-accounts create mcp-printer-relay --project "$PRINTER_PROJECT"

gcloud secrets create mcp-printer-worker-token --replication-policy=automatic --data-file=data/worker-token --project "$PRINTER_PROJECT"

gcloud secrets add-iam-policy-binding mcp-printer-worker-token --member="serviceAccount:${PRINTER_SA}" --role=roles/secretmanager.secretAccessor --project "$PRINTER_PROJECT"
```

The deployer needs Cloud Run/Cloud Build deployment permissions and permission to act as this service account. Your source-build service account also needs the appropriate build permissions for your project's policy. The runtime service account only needs access to this particular secret; do not grant it broad project administration.

The first deployment uses a placeholder origin because Google assigns the service URL on creation. `/healthz` works; public forwarding is unavailable until the next command sets the real URL.

```sh
gcloud run deploy "$PRINTER_SERVICE" --source . --project "$PRINTER_PROJECT" --region "$PRINTER_REGION" --allow-unauthenticated --service-account "$PRINTER_SA" --set-secrets MCP_WORKER_TOKEN=mcp-printer-worker-token:1 --set-env-vars MCP_PRINTER_PUBLIC_URL=https://bootstrap.invalid --max=1 --max-instances=1 --min=0 --concurrency=80 --timeout=60 --cpu=1 --memory=512Mi

export PRINTER_PUBLIC_URL="$(gcloud run services describe "$PRINTER_SERVICE" --project "$PRINTER_PROJECT" --region "$PRINTER_REGION" --format='value(status.url)')"

gcloud run services update "$PRINTER_SERVICE" --project "$PRINTER_PROJECT" --region "$PRINTER_REGION" --update-env-vars "MCP_PRINTER_PUBLIC_URL=${PRINTER_PUBLIC_URL}"
```

Use the resulting `https://…run.app` origin, without `/mcp`, in Mac configuration. The public MCP URL is `${PRINTER_PUBLIC_URL}/mcp`. Google manages HTTPS. Public ingress is required for browser OAuth and MCP; application authentication happens on the Mac and worker endpoints still require their token. Do not put an IAM browser login in front of the application.

For later deployments use the known real origin instead of `https://bootstrap.invalid`. Keep traffic at 100% to one revision; expect in-flight calls to fail during deployments.

## Register the MCP client and run the worker

Obtain the exact HTTPS callback from the intended client's current connection screen/documentation. Enter the same chosen client ID in that client's OAuth configuration; leave client secret blank (public S256 PKCE client). Do not guess/wildcard callback URLs. Dynamic registration is disabled.

```sh
.venv/bin/python -m print_service.remote_server register-client --public-url "$PRINTER_PUBLIC_URL" --client-id printer-chatgpt --redirect-uri 'https://EXACT-CALLBACK-FROM-CLIENT'

.venv/bin/python -m print_service.mac_worker run --public-url "$PRINTER_PUBLIC_URL" --read-only
```

Start read-only for the first connection check. Discovery/sign-in/listing work, but upload/print/cancel are denied. Once verified, stop with Ctrl-C and rerun without `--read-only`. Do not run the separate local HTTP server for this deployment.

```sh
curl -fsS "${PRINTER_PUBLIC_URL}/healthz"
curl -fsS "${PRINTER_PUBLIC_URL}/.well-known/oauth-authorization-server"
curl -i -X POST "${PRINTER_PUBLIC_URL}/mcp" -H 'Content-Type: application/json' --data '{}'
```

With the worker running, discovery returns JSON and an unauthenticated MCP POST returns 401 with a Bearer discovery challenge. With the worker stopped, public auth/MCP requests return 503 after presence expires. `/healthz` only checks the relay process, not printer readiness. A 421 suggests an origin/Host mismatch. A 504 means the request may have been accepted: preserve its print request ID before retrying. Never change request IDs automatically after a timeout.

Use the actual target client to verify OAuth callbacks and file delivery. Native ChatGPT mobile availability is a client capability and has not been verified by local tests.

## Start automatically on macOS

Only after foreground verification:

```sh
.venv/bin/python scripts/render_worker_launchagent.py --public-url "$PRINTER_PUBLIC_URL" --output data/com.mcpprinter.worker.plist

mkdir -p "$HOME/Library/LaunchAgents"
cp data/com.mcpprinter.worker.plist "$HOME/Library/LaunchAgents/com.mcpprinter.worker.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.mcpprinter.worker.plist"
```

The renderer writes absolute paths and contains no token/password. It does not install/load anything itself. Logs go under private `data/logs`. macOS may require you to allow filesystem/printing access for the Python process. Sleep stops printing connectivity; a launch agent does not keep the Mac awake.

Stop/uninstall the background worker:

```sh
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.mcpprinter.worker.plist"
```

Password rotation: run `remote_server init`, then restart the worker. Revoke clients using `remote_server revoke-all` locally. Worker-token rotation: stop worker, privately replace its token file, add that file as a new Secret Manager version, update Cloud Run's pinned secret version, then restart. Do not use the printer password as a worker token.

## Verification and repository handoff

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m pip check
```

Tests use fake printer adapters and temporary data, including OAuth through the actual relay/worker path, isolated cookies, PDF delivery, duplicate printing requests, result loss, mailbox expiry, capacity, worker credentials and process locking. No physical print is submitted. Docker/cloud deployment and real-client testing are separate checks.

Repository: https://github.com/MaanavKhungar/auto-print-mcp. Review `git status --short --ignored` before committing; do not force-add data, artifacts, .env or virtual environments. Copy `mcp.example.json` to the ignored `mcp.json` and customize absolute paths when using a local stdio client.

## Read-only connection checks

After connecting your MCP client, ask it to call `test_connection`. Success confirms that this particular request reached the Mac through authentication and the polling relay. The response reports the service version and whether the worker is read-only; it does not access the printer.

Then call `get_printer_status` (default queue) or supply `printer_id` from `list_printers`. This reads the OS queue state and explicitly reports `physical_connection_verified: false`. An idle queue does not establish USB connection, printer power or consumable levels. Both tools work in read-only mode and never reserve/submit print jobs. If the Mac cannot be reached, the relay returns its HTTP unavailable/timeout error; an unreachable tool cannot return a successful diagnostic. Restart the worker and refresh the client's tool list after updating.

## Attachment URL troubleshooting

`upload_pdf` requires the host-provided file object described at https://developers.openai.com/plugins/reference#file-apis. Its schema declares all four string properties; only `download_url` and `file_id` are required. Refresh the client's tool definitions after schema updates.

`sandbox:/mnt/data/...` is internal to ChatGPT and cannot be fetched by the Mac. Never copy that path into `download_url` or invent a signed URL. If an artifact generated in the chat does not receive a downloadable file reference, download it and reattach the actual PDF through the attachment picker, then retry `upload_pdf`. Host/client file-reference support still needs to work; schema metadata cannot make a sandbox path externally reachable. This is separate from OAuth and the Cloud Run connection.

Rejected URL errors distinguish unsupported schemes from unsupported hosts. They expose no signed path or query. Only the existing exact HTTPS file hosts are accepted; supporting a new delivery hostname requires checking the actual host first.

The observed ChatGPT delivery host `oaisdmntprindiasocentral.blob.core.windows.net` is supported as an exact hostname alongside `files.oaiusercontent.com` and `files.openai.com`. Other Azure Blob accounts are not implicitly trusted. HTTPS, port, credential, redirect, download-size and PDF-content checks remain in effect. This validation runs on the Mac; restart its worker after changes.

## Setup and authorization pages

The relay serves a public `/setup` page directly, even when the printer worker is offline. It contains only the configured MCP URL, OAuth client ID and callback registration instructions. There is no public registration form or worker/printer setup guide. The URL is derived from `MCP_PRINTER_PUBLIC_URL`; the displayed client ID defaults to `printer-chatgpt` and can be overridden with `MCP_PRINTER_CLIENT_ID`. Changing the displayed ID does not register it: the corresponding client and exact callbacks must still exist in the local OAuth database.

The OAuth sign-in, invalid-password, expired-connection and callback-handoff pages share the same responsive light/dark/system design. Passwords are never echoed on retry. The login form retains Origin/CSRF checks, secure cookies and the existing rate limit. The success page retains nonce-authorized callback navigation to avoid redirect-chain CSP failures. Static UI assets are public at `/ui/styles.css` and `/ui/app.js`, and contain no credentials.

Deploy the updated relay to publish `/setup` and the assets. Update the Windows/macOS checkout to the same version and restart the printer worker to use the new OAuth pages. Existing local OAuth data and printer settings require no migration. UI changes are based on `feature/windows-support`; they preserve its Windows adapter and database-handle fixes. Browser checks use temporary fake credentials and never print.
