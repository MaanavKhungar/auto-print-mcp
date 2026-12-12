import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock
from pypdf import PdfWriter
from print_service import PrintError, PrinterInfo, PrintService, PrintSubmission
from print_service.adapters.macos import MacOSPrinterAdapter
from print_service.cli import main
from print_service.storage import JobStore


def result(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class AdapterTests(unittest.TestCase):
    def test_lists_idle_busy_and_disabled_queues_and_default(self):
        runner = Mock(side_effect=[result(
            "printer Brother is idle.  enabled since today\n"
            "printer Busy now printing Busy-2. enabled since today\n"
            "printer Paused disabled since today -\n\tPaused\n"),
            result("system default destination: Brother\n")])
        printers = MacOSPrinterAdapter(runner=runner).list_printers()
        self.assertEqual([p.state for p in printers], ["idle", "processing", "disabled"])
        self.assertTrue(printers[0].is_default)
        self.assertFalse(printers[1].is_default)
        self.assertEqual(runner.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_no_queues_is_empty_but_backend_errors_are_not(self):
        runner = Mock(return_value=result(stderr="lpstat: No destinations added.\n", returncode=1))
        self.assertEqual(MacOSPrinterAdapter(runner=runner).list_printers(), [])
        runner.return_value = result(stderr="lpstat: Bad file descriptor", returncode=1)
        with self.assertRaises(PrintError) as caught:
            MacOSPrinterAdapter(runner=runner).list_printers()
        self.assertEqual(caught.exception.code, "backend_unavailable")

    def test_submit_keeps_file_name_as_one_argument_and_parses_job_id(self):
        runner = Mock(return_value=result("request id is Brother-42 (1 file(s))\n"))
        path = Path("/tmp/a space; $(not-a-command).pdf")
        submission = MacOSPrinterAdapter(runner=runner).submit_pdf("Brother", path)
        self.assertEqual(submission.native_job_id, "Brother-42")
        self.assertEqual(runner.call_args.args[0], ["/usr/bin/lp", "-d", "Brother", "-n", "1", "--", str(path)])
        self.assertNotIn("shell", runner.call_args.kwargs)

    def test_uncertain_submission_is_not_retried(self):
        for response in [subprocess.TimeoutExpired("lp", 30), result("unexpected success output")]:
            runner = Mock()
            if isinstance(response, Exception):
                runner.side_effect = response
            else:
                runner.return_value = response
            with self.assertRaises(PrintError) as caught:
                MacOSPrinterAdapter(runner=runner).submit_pdf("Brother", Path("/tmp/test.pdf"))
            self.assertEqual(caught.exception.code, "submission_unknown")
            self.assertEqual(runner.call_count, 1)

    def test_rejected_job_is_reported(self):
        runner = Mock(return_value=result(stderr="lp: Unknown destination", returncode=1))
        with self.assertRaises(PrintError) as caught:
            MacOSPrinterAdapter(runner=runner).submit_pdf("Missing", Path("/tmp/test.pdf"))
        self.assertEqual(caught.exception.code, "submission_failed")

    def test_no_default_printer_is_allowed_in_listing(self):
        runner = Mock(side_effect=[result("printer Brother is idle. enabled since today\n"),
                                   result("no system default destination\n", returncode=1)])
        self.assertFalse(MacOSPrinterAdapter(runner=runner).list_printers()[0].is_default)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test file.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        with self.path.open("wb") as f:
            writer.write(f)
        self.adapter = Mock()
        self.adapter.list_printers.return_value = [PrinterInfo("Brother", "idle", "idle", True)]
        self.adapter.submit_pdf.return_value = PrintSubmission("Brother", "Brother-42")
        self.service = PrintService(self.adapter, store=JobStore(Path(self.temp.name) / "data"))

    def test_prepare_validates_without_submitting(self):
        plan = self.service.prepare_pdf(self.path)
        self.assertEqual((plan.printer_id, plan.pages, plan.copies), ("Brother", 1, 1))
        self.adapter.submit_pdf.assert_not_called()

    def test_submit_calls_adapter_once_with_resolved_path(self):
        submission = self.service.submit_pdf(self.path, "Brother")
        self.assertEqual(submission.state, "submitted")
        self.adapter.submit_pdf.assert_called_once()
        printer, snapshot = self.adapter.submit_pdf.call_args.args
        self.assertEqual(printer, "Brother")
        self.assertEqual(snapshot.read_bytes(), self.path.read_bytes())
        self.assertNotEqual(snapshot, self.path.resolve())

    def test_bad_documents_never_submit(self):
        bad = Path(self.temp.name) / "bad.pdf"
        bad.write_text("not a PDF")
        cases = [(Path(self.temp.name) / "missing.pdf", "document_not_found"),
                 (bad, "invalid_pdf"), (Path(self.temp.name), "invalid_pdf")]
        for path, code in cases:
            with self.subTest(code=code, path=path):
                with self.assertRaises(PrintError) as caught:
                    self.service.submit_pdf(path)
                self.assertEqual(caught.exception.code, code)
        self.adapter.submit_pdf.assert_not_called()

    def test_corrupt_encrypted_and_empty_pdfs_are_rejected(self):
        bad = Path(self.temp.name) / "corrupt.pdf"
        bad.write_bytes(b"%PDF-1.7\ninvalid")
        with self.assertRaises(PrintError) as caught:
            self.service.submit_pdf(bad)
        self.assertEqual(caught.exception.code, "invalid_pdf")
        for encrypted in [True, False]:
            writer = PdfWriter()
            if encrypted:
                writer.add_blank_page(width=100, height=100)
                writer.encrypt("secret")
            with bad.open("wb") as f:
                writer.write(f)
            with self.assertRaises(PrintError) as caught:
                self.service.submit_pdf(bad)
            self.assertEqual(caught.exception.code, "encrypted_pdf" if encrypted else "invalid_pdf")
        self.adapter.submit_pdf.assert_not_called()

    def test_limit_and_invalid_queue_prevent_submission(self):
        with self.assertRaises(PrintError) as caught:
            PrintService(self.adapter, max_pdf_bytes=1).submit_pdf(self.path)
        self.assertEqual(caught.exception.code, "document_too_large")
        with self.assertRaises(PrintError) as caught:
            self.service.submit_pdf(self.path, "NotInstalled")
        self.assertEqual(caught.exception.code, "printer_not_found")
        self.adapter.list_printers.return_value = [PrinterInfo("Brother", "disabled", "paused", True)]
        with self.assertRaises(PrintError) as caught:
            self.service.submit_pdf(self.path)
        self.assertEqual(caught.exception.code, "printer_disabled")
        self.adapter.submit_pdf.assert_not_called()

    def test_no_printer_or_no_default_are_explicit_errors(self):
        for printers, code in [([], "no_printers"), ([PrinterInfo("Brother", "idle", "idle")], "printer_required")]:
            self.adapter.list_printers.return_value = printers
            with self.assertRaises(PrintError) as caught:
                self.service.submit_pdf(self.path)
            self.assertEqual(caught.exception.code, code)

    def test_cli_dry_run_json_and_submission_share_service(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(["print", str(self.path), "--dry-run", "--json"], service=self.service)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["state"], "ready")
        self.adapter.submit_pdf.assert_not_called()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(["print", str(self.path), "--json"], service=self.service)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["native_job_id"], "Brother-42")
        self.adapter.submit_pdf.assert_called_once()

    def test_cli_listing_and_errors_are_machine_readable(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(["list", "--json"], service=self.service)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["printers"][0]["printer_id"], "Brother")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["print", "/missing.pdf", "--json"], service=self.service)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "document_not_found")


if __name__ == "__main__":
    unittest.main()
