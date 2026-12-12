# Remote MCP Printer with Cloudflare Tunnel

This extends the existing service; SQLite, uploaded PDFs, spool snapshots and OAuth grants stay on the Mac. The stdio server remains available. No Cloud Run or cloud storage is required. The Mac must be awake, online, connected to the printer, and running both processes. Cloudflare can process HTTPS traffic; the tunnel is not opaque end-to-end encryption from the client to the Mac.

## Cloudflare side

1. Create/sign into a Cloudflare account on its free plan. Add a domain you own and complete its DNS/nameserver activation. Domain registration/renewal is separate from the free tunnel and HTTPS certificate.
2. Open **Networking → Tunnels → Create Tunnel** (some dashboards place this under Cloudflare One → Networks → Connectors). Choose the cloudflared connector and name it `mcp-printer`.
3. Select macOS and follow Cloudflare's displayed installation and connector commands on this Mac. Treat the tunnel token as a secret: run it locally, do not paste it into chat or commit it. Follow the dashboard's instructions for installing it as a persistent service if desired.
4. Add a published application/public hostname: `printer.YOURDOMAIN`, service type **HTTP**, URL **127.0.0.1:8765**. Leave path empty. Preserve the public hostname in the Host header (do not override it to localhost).
5. Route the whole hostname, including `/.well-known/*`, `/authorize`, `/oauth/login`, `/token`, `/revoke` and `/mcp`. Do not add an interactive Cloudflare Access login or browser challenge in front of these paths; the MCP server provides OAuth. Do not enable caching for this hostname.
6. Use `https://printer.YOURDOMAIN/mcp` as the MCP endpoint. Cloudflare manages its public certificate. No router port forwarding and no local certificate are needed.

Official guide: https://developers.cloudflare.com/tunnel/get-started/

## Configure the Mac service

Run in Terminal:

```sh
cd "/absolute/path/to/auto-print-mcp"
.venv/bin/python -m pip install -e .
.venv/bin/python -m print_service.remote_server init
```

Choose a unique password of at least 16 characters. It is entered privately using getpass. Only a salted scrypt hash is saved in `data/remote-config.json` with mode 0600. Do not supply it as a command-line flag or paste it into chat.

Register each connecting application's exact HTTPS OAuth callback. Obtain that callback from the application's current MCP connection screen/documentation; do not guess a callback or use wildcards. Choose a client ID, e.g. `printer-chatgpt`, and enter that same ID into the client connection form.

```sh
.venv/bin/python -m print_service.remote_server register-client \
  --public-url https://printer.YOURDOMAIN \
  --client-id printer-chatgpt \
  --redirect-uri 'https://EXACT-CALLBACK-FROM-CLIENT'
```

This is a public PKCE client: leave client secret blank. Dynamic client registration is intentionally disabled. Additional exact callbacks can be supplied by repeating `--redirect-uri` in the same registration command. Registration replaces that client's prior callback list. Each client may use its own ID while sharing the same printer account.

Start the service:

```sh
.venv/bin/python -m print_service.remote_server serve \
  --public-url https://printer.YOURDOMAIN
```

It binds only to `127.0.0.1:8765`; keep this Terminal open. Add `--read-only` for initial connection tests: uploads, printing and cancellation will be denied. Run `cloudflared` separately as Cloudflare instructs. Persistent launch-at-login for the Python service is a subsequent deployment step, not installed automatically here.

Check discovery and authorization without printing:

```sh
curl -fsS https://printer.YOURDOMAIN/.well-known/oauth-authorization-server
curl -fsS https://printer.YOURDOMAIN/.well-known/oauth-protected-resource/mcp
curl -i -X POST https://printer.YOURDOMAIN/mcp \
  -H 'Content-Type: application/json' --data '{}'
```

Discovery should return JSON and list the printer scope; the unauthenticated MCP request should return **401** with a `WWW-Authenticate` discovery challenge. An HTML login page from Cloudflare means an Access/browser challenge is blocking the protocol. A 502 usually means the local service/connector is stopped or the port is wrong. A 421 means the public Host header does not match `--public-url`.

In an MCP client supporting remote Streamable HTTP and OAuth, enter the endpoint, OAuth, chosen client ID and blank client secret. Sign in on this server's printer password page and explicitly allow the connection. Client/mobile feature availability still needs testing in the intended application; exposing HTTPS does not enable a client feature that is absent.

## Remote tools and PDF delivery

- `list_printers`
- `upload_pdf(file)` with `_meta.openai/fileParams = ["file"]`; returns content-derived `document_id`, page count and byte count, never prints.
- `print_document(document_id, request_id, printer_id?)`; one copy. Retry with the same request ID and document/printer selection. A new request ID intentionally means another copy.
- `list_print_jobs`, `get_print_job`, `cancel_print_job` retain existing tracking behavior. Physical output is never guaranteed by a completed queue record.

The remote endpoint never exposes the local `print_pdf` or `validate_pdf` arbitrary-path tools. Normal remote job responses omit document paths. ChatGPT file objects declare required `download_url` and `file_id` plus optional `mime_type` and `file_name`. Original PDF bytes are fetched from exact HTTPS `files.oaiusercontent.com`, `files.openai.com`, or `oaisdmntprindiasocentral.blob.core.windows.net` hosts, without redirects or proxy environment variables. Downloads have a 30-second network timeout and a 25 MiB limit, and are parsed before storage. Signed URLs are not persisted and HTTP client/access logging is disabled. Other clients' attachment hosts are not supported yet.

Uploaded PDF content is stored privately in `data/documents/<sha256>.pdf`; print snapshots and SQLite reservations remain in their existing locations. Upload and printing are separate explicit actions. PDFs are retained indefinitely for now; no automatic deletion policy is installed.

## Authentication and maintenance

The SDK performs OAuth callback validation, S256 PKCE and resource-bound bearer authorization. Access tokens expire after 15 minutes; refresh tokens rotate and a connection family lasts up to 30 days. Authorization codes and refresh tokens are exchanged atomically; replay revokes their family. Tokens are hashed as SQLite lookup keys. Each grant is bound to the configured public resource and password hash. Public request bodies are capped at 64 KiB before parsing (PDFs travel by URL). Pending sign-ins are capped; expired grants are pruned when authorizations begin. The login form checks Origin, a secure HttpOnly SameSite cookie and CSRF nonce, and applies a shared persisted failed-attempt limit. Public enrollment is disabled.

To revoke all connections:

```sh
.venv/bin/python -m print_service.remote_server revoke-all
```

To rotate the password, run `init` again and **restart the HTTP process**. Old grants become invalid after that restart; clients must reconnect. Changing the hostname also requires restarting with the new URL, updating the tunnel/client endpoint and reconnecting. OAuth state is local in `data/oauth.sqlite3`; protect backups just like printer PDFs. Expired OAuth records are pruned when new authorizations begin.

This is one shared account: every authorized connection can print and cancel service-owned jobs. Client registration and a password are not per-person permissions. A stolen access token remains useful until expiry or revocation. Do not share the account/tunnel secrets publicly.

## Verification

Run `.venv/bin/python -m unittest discover -s tests -v`. Automated protocol tests use fake adapters and temporary data; they do not print paper. Public Cloudflare routing, a real client's OAuth callback/imported file schema and actual remote printing must be verified after domain/tunnel setup.
