"""Test-only stdio server: never imports or invokes a physical printer adapter."""
from pathlib import Path
import sys
from print_service import PrinterInfo, PrintService, PrintSubmission
from print_service.mcp_server import create_server
from print_service.storage import JobStore


class FakeAdapter:
    def __init__(self, root):
        self.root = root

    def list_printers(self):
        return [PrinterInfo("FakePrinter", "idle", "test-only", True)]

    def submit_pdf(self, printer_id, path):
        with (self.root / "fake-submissions.log").open("a") as f:
            f.write("submitted\n")
        return PrintSubmission(printer_id, "FakePrinter-42")

    def get_job_status(self, printer_id, native_job_id):
        return {"state": "active", "detail": "test-only active job"}

    def cancel_job(self, native_job_id):
        with (self.root / "fake-cancellations.log").open("a") as f:
            f.write(native_job_id + "\n")


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    service = PrintService(FakeAdapter(directory), store=JobStore(directory))
    create_server(service, read_only="--read-only" in sys.argv).run(transport="stdio")
