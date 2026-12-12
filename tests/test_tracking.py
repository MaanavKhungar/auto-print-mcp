from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock
from pypdf import PdfWriter
from print_service import PrintError, PrinterInfo, PrintService, PrintSubmission
from print_service.adapters.macos import MacOSPrinterAdapter
from print_service.storage import JobStore


class TrackingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pdf = self.root / "test.pdf"
        self.write_pdf()
        self.adapter = Mock()
        self.adapter.list_printers.return_value = [PrinterInfo("Brother", "idle", "idle", True)]
        self.adapter.submit_pdf.return_value = PrintSubmission("Brother", "Brother-42")
        self.store = JobStore(self.root / "data")
        self.service = PrintService(self.adapter, store=self.store)

    def write_pdf(self, width=100):
        writer = PdfWriter()
        writer.add_blank_page(width=width, height=100)
        with self.pdf.open("wb") as f:
            writer.write(f)

    def test_replay_survives_service_restart_and_default_queue_change(self):
        first = self.service.submit_pdf(self.pdf, request_id="same-request")
        other_adapter = Mock()
        restarted = PrintService(other_adapter, store=JobStore(self.store.data_dir))
        again = restarted.submit_pdf(self.pdf, request_id="same-request")
        self.assertEqual(first.job_id, again.job_id)
        self.assertTrue(again.replayed)
        other_adapter.list_printers.assert_not_called()
        other_adapter.submit_pdf.assert_not_called()
        self.assertEqual(len(restarted.list_jobs()), 1)

    def test_changed_content_or_printer_with_same_id_conflicts(self):
        self.service.submit_pdf(self.pdf, request_id="same")
        with self.assertRaises(PrintError) as caught:
            self.service.submit_pdf(self.pdf, "Brother", request_id="same")
        self.assertEqual(caught.exception.code, "request_conflict")
        self.write_pdf(width=200)
        with self.assertRaises(PrintError) as caught:
            self.service.submit_pdf(self.pdf, request_id="same")
        self.assertEqual(caught.exception.code, "request_conflict")
        self.assertEqual(self.adapter.submit_pdf.call_count, 1)

    def test_new_ids_intentionally_create_new_jobs(self):
        a = self.service.submit_pdf(self.pdf, request_id="one")
        b = self.service.submit_pdf(self.pdf, request_id="two")
        self.assertNotEqual(a.job_id, b.job_id)
        self.assertEqual(self.adapter.submit_pdf.call_count, 2)

    def test_concurrent_requests_across_independent_connections_submit_once(self):
        count = 0
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def submit(printer, path):
            nonlocal count
            with lock:
                count += 1
            return PrintSubmission(printer, "Brother-42")

        self.adapter.submit_pdf.side_effect = submit

        def call(_):
            service = PrintService(self.adapter, store=JobStore(self.store.data_dir))
            barrier.wait(timeout=10)
            return service.submit_pdf(self.pdf, request_id="concurrent")

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = list(pool.map(call, range(4)))
        self.assertEqual(count, 1)
        self.assertEqual(len({j.job_id for j in jobs}), 1)
        self.assertEqual(len(list(self.store.spool_dir.glob("*.pdf"))), 1)

    def test_uncertainty_and_rejection_are_persisted_without_retry(self):
        for error, state in [("submission_unknown", "submission_unknown"), ("submission_failed", "failed")]:
            with self.subTest(error=error):
                self.adapter.submit_pdf.side_effect = PrintError(error, "simulated")
                job = self.service.submit_pdf(self.pdf, request_id=error)
                self.assertEqual(job.state, state)
                before = self.adapter.submit_pdf.call_count
                replay = self.service.submit_pdf(self.pdf, request_id=error)
                self.assertTrue(replay.replayed)
                self.assertEqual(replay.error_code, error)
                self.assertEqual(self.adapter.submit_pdf.call_count, before)

    def test_crash_window_reservation_is_not_resubmitted(self):
        job = self.service.submit_pdf(self.pdf, request_id="crash")
        # Model the durable row left when a process exits before saving its outcome.
        self.store.update(job.job_id, state="submitting", native_job_id=None)
        replay = self.service.submit_pdf(self.pdf, request_id="crash")
        self.assertEqual(replay.state, "submitting")
        self.assertTrue(replay.replayed)
        self.assertEqual(self.adapter.submit_pdf.call_count, 1)

    def test_snapshot_is_independent_of_source_changes(self):
        original = self.pdf.read_bytes()

        def submit(printer, snapshot):
            self.pdf.write_bytes(b"source changed after validation")
            self.assertEqual(snapshot.read_bytes(), original)
            return PrintSubmission(printer, "Brother-42")

        self.adapter.submit_pdf.side_effect = submit
        job = self.service.submit_pdf(self.pdf, request_id="snapshot")
        self.assertEqual(job.state, "submitted")

    def test_dry_run_creates_no_job_and_invalid_ids_do_not_submit(self):
        self.service.prepare_pdf(self.pdf)
        self.assertEqual(self.service.list_jobs(), [])
        for request_id in ["", "bad space", "../bad", "x" * 129, 7]:
            with self.assertRaises(PrintError):
                self.service.submit_pdf(self.pdf, request_id=request_id)
        self.adapter.submit_pdf.assert_not_called()

    def test_job_status_history_loss_and_cancellation(self):
        job = self.service.submit_pdf(self.pdf, request_id="status")
        self.adapter.get_job_status.return_value = {"state": "active", "detail": "active"}
        self.assertEqual(self.service.get_job(job.job_id).state, "active")
        cancelled = self.service.cancel_job(job.job_id)
        self.assertEqual(cancelled.state, "cancellation_requested")
        self.service.cancel_job(job.job_id)
        self.adapter.cancel_job.assert_called_once_with("Brother-42")
        self.adapter.get_job_status.return_value = {"state": "unknown", "detail": "purged"}
        self.assertEqual(self.service.get_job(job.job_id).state, "cancellation_requested")
        self.adapter.get_job_status.return_value = {"state": "finished", "detail": "native disposition unknown"}
        self.assertEqual(self.service.get_job(job.job_id).state, "finished")
        with self.assertRaises(PrintError):
            self.service.cancel_job("not-owned")


class MacOSStatusTests(unittest.TestCase):
    @staticmethod
    def result(output="", code=0):
        return subprocess.CompletedProcess([], code, output, "")

    def test_active_finished_and_purged_are_distinct(self):
        for responses, state in [([self.result("Brother-42 user 10 date\n")], "active"),
                                 ([self.result(), self.result("Brother-42 user 10 date\n")], "finished"),
                                 ([self.result(), self.result()], "unknown")]:
            adapter = MacOSPrinterAdapter(runner=Mock(side_effect=responses))
            self.assertEqual(adapter.get_job_status("Brother", "Brother-42")["state"], state)

    def test_cancel_passes_only_specific_job(self):
        runner = Mock(return_value=self.result())
        MacOSPrinterAdapter(runner=runner).cancel_job("Brother-42")
        self.assertEqual(runner.call_args.args[0], ["/usr/bin/cancel", "Brother-42"])
