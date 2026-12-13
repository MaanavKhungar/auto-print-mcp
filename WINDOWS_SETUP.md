# Windows printer setup

Use the feature/windows-support branch. The Windows adapter allows only the local
Brother DCP-L2520D series queue. It leaves the Windows default printer unchanged.
PDF pages are rasterized in grayscale and fitted to the printable area using the
driver paper settings. The spooler can discard completed jobs, so a missing job
does not establish physical completion.

## Local use

From the repository root in PowerShell, use the project interpreter.

    .\.venv\Scripts\python.exe -m print_service list
    .\.venv\Scripts\python.exe -m print_service print "C:\path\document.pdf" --dry-run

The ignored mcp.json contains the command for a local stdio client. This starts
a server on demand. The remote ChatGPT connector uses the polling worker below.

For a fresh install with Python 3.12 and the printer driver already installed,
create a virtual environment and install the dependencies.

    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt -e ".[windows]"

## Existing Cloud Run relay

Keep data private to the account running the worker. Stop the old worker first.
Transfer worker-token, remote-config.json and oauth.sqlite3 from the stopped
service into data using a secure channel. Preserve the existing relay-url.txt,
which contains the trusted HTTPS relay origin. Never send those credentials in chat.
Moving only these files starts a fresh job history. Check pending jobs on the old
computer and avoid replaying earlier print requests.

Run scripts\start_windows_worker.cmd under your Windows account. Leave the console
open while using the relay. Stop it with Ctrl+C before starting another worker.
Use test_connection and get_printer_status before requesting physical output.
The worker needs outbound HTTPS only. It does not open a listening port.
