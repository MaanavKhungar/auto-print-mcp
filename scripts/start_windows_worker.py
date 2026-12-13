"""Run the existing relay worker with local Windows settings."""
from pathlib import Path
import sqlite3
import sys
from print_service.mac_worker import main
from print_service.remote_server import check_origin

if __name__ == "__main__":
    data = Path(__file__).resolve().parents[1] / "data"
    origin = check_origin((data / "relay-url.txt").read_text().strip())
    db = sqlite3.connect((data / "oauth.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        if not db.execute("SELECT 1 FROM grants WHERE kind='client' LIMIT 1").fetchone():
            raise SystemExit("No registered OAuth client. Check the restored database.")
    finally:
        db.close()
    sys.argv = [sys.argv[0], "--data-dir", str(data), "run", "--public-url", origin]
    main()
