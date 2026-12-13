from pathlib import Path
from dataclasses import replace
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from uuid import uuid4
from pypdf import PdfReader
from .adapters.base import PrinterAdapter
from .errors import PrintError
from .models import PrintPlan, TrackedJob
from .storage import JobStore, now


class PrintService:
    """Platform-independent validation and submission; no network or background process."""

    def __init__(self, adapter: PrinterAdapter, *, max_pdf_bytes=25 * 1024 * 1024, store=None):
        self.adapter = adapter
        self.max_pdf_bytes = max_pdf_bytes
        self.store = store  # Lazy by default; read-only listing/dry runs create no database.

    def _store(self):
        if self.store is None:
            self.store = JobStore()
        return self.store

    def list_printers(self):
        return self.adapter.list_printers()

    def get_printer_status(self, printer_id=None):
        printers=self.list_printers()
        if not printers:
            raise PrintError("no_printers", "No printer queues are configured.")
        selected=next((p for p in printers if p.printer_id == printer_id),None) if printer_id is not None else next((p for p in printers if p.is_default),None)
        if selected is None:
            if printer_id is None:
                raise PrintError("printer_required", "No default printer is set; provide printer_id.")
            raise PrintError("printer_not_found", "The requested printer queue is not configured.")
        return {**selected.to_dict(), "source": "os_print_queue", "physical_connection_verified": False,
                "note": "Queue status does not confirm printer power, USB connectivity, paper or toner."}

    def _validate_pdf(self, document_path):
        try:
            path = Path(document_path).expanduser().resolve()
            size = path.stat().st_size
            if not path.is_file():
                raise PrintError("invalid_pdf", "Document must be a regular PDF file.")
            if size > self.max_pdf_bytes:
                raise PrintError("document_too_large", f"PDF exceeds the {self.max_pdf_bytes}-byte limit.")
            with path.open("rb") as stream:
                if not stream.read(1024).lstrip().startswith(b"%PDF-"):
                    raise PrintError("invalid_pdf", "Document does not have a PDF header.")
                stream.seek(0)
                reader = PdfReader(stream)
                if reader.is_encrypted:
                    raise PrintError("encrypted_pdf", "Password-protected PDFs are not supported in this increment.")
                pages = len(reader.pages)
                if not pages:
                    raise PrintError("invalid_pdf", "PDF must contain at least one page.")
            return path, pages
        except FileNotFoundError as exc:
            raise PrintError("document_not_found", "The PDF file does not exist.") from exc
        except PermissionError as exc:
            raise PrintError("document_unreadable", "The PDF file cannot be read.") from exc
        except PrintError:
            raise
        except Exception as exc:
            raise PrintError("invalid_pdf", "The document could not be read as a valid PDF.") from exc

    def prepare_pdf(self, document_path, printer_id=None):
        path, pages = self._validate_pdf(document_path)
        printers = self.list_printers()
        if not printers:
            raise PrintError("no_printers", "No printer queues are configured.")
        if printer_id is None:
            selected = next((p for p in printers if p.is_default), None)
            if selected is None:
                raise PrintError("printer_required", "No default printer is set. Choose a queue with --printer.")
        else:
            selected = next((p for p in printers if p.printer_id == printer_id), None)
            if selected is None:
                raise PrintError("printer_not_found", f"Printer queue is not configured: {printer_id}")
        if selected.state == "disabled":
            raise PrintError("printer_disabled", f"Printer queue is disabled: {selected.printer_id}")
        return PrintPlan(selected.printer_id, str(path), pages)

    def submit_pdf(self, document_path, printer_id=None, request_id=None):
        request_id = str(uuid4()) if request_id is None else request_id
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_id):
            raise PrintError("invalid_request_id", "Use a request ID of 1–128 letters, digits, dots, colons, underscores or hyphens, starting with a letter or digit.")
        source, _ = self._validate_pdf(document_path)
        store = self._store()
        # Submit immutable owned bytes, not a user path that may change after hashing.
        snapshot = None
        reserved = False
        try:
            with source.open("rb") as original, tempfile.NamedTemporaryFile(dir=store.spool_dir, suffix=".pdf", delete=False) as output:
                snapshot = Path(output.name)
                digest = hashlib.sha256()
                total = 0
                while chunk := original.read(65536):
                    total += len(chunk)
                    if total > self.max_pdf_bytes:
                        raise PrintError("document_too_large", "PDF exceeds the configured size limit.")
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            _, pages = self._validate_pdf(snapshot)
            document_hash = digest.hexdigest()
            fingerprint = hashlib.sha256(json.dumps({"sha256": document_hash, "requested_printer": printer_id, "copies": 1}, sort_keys=True).encode()).hexdigest()
            previous = store.by_request(request_id)
            if previous:
                if previous.fingerprint != fingerprint:
                    raise PrintError("request_conflict", "This request ID was already used for different PDF contents or printer selection.")
                return replace(previous, replayed=True)
            plan = self.prepare_pdf(snapshot, printer_id)
            timestamp = now()
            candidate = TrackedJob(
                job_id=str(uuid4()), request_id=request_id, fingerprint=fingerprint,
                printer_id=plan.printer_id, document_path=str(source), spool_path=str(snapshot),
                document_sha256=document_hash, pages=pages, state="submitting",
                created_at=timestamp, updated_at=timestamp,
            )
            job, reserved = store.reserve(candidate)
            if not reserved:
                return replace(job, replayed=True)
            try:
                submitted = self.adapter.submit_pdf(job.printer_id, snapshot)
            except PrintError as exc:
                state = "submission_unknown" if exc.code == "submission_unknown" else "failed"
                return store.update(job.job_id, state=state, error_code=exc.code, error_message=exc.message)
            except Exception:
                return store.update(job.job_id, state="submission_unknown", error_code="submission_unknown", error_message="Unexpected backend error; acceptance is uncertain. Do not resubmit with a new request ID without checking the print queue.")
            try:
                return store.update(job.job_id, state="submitted", native_job_id=submitted.native_job_id)
            except sqlite3.Error as exc:
                raise PrintError("submission_unknown", f"Job {job.job_id} may have been accepted but its outcome could not be saved. Reuse request ID {request_id}; do not start a new request.") from exc
        finally:
            if snapshot is not None and not reserved:
                snapshot.unlink(missing_ok=True)

    def list_jobs(self, limit=20):
        return self._store().list(limit)

    def get_job(self, job_id, refresh=True):
        store = self._store()
        job = store.get(job_id)
        if refresh and job.native_job_id and job.state not in {"failed", "finished"}:
            status = self.adapter.get_job_status(job.printer_id, job.native_job_id)
            state = status["state"]
            if state == "unknown":
                state = job.state  # History may be purged; retain the last known application state.
            elif state == "active" and job.state == "cancellation_requested":
                state = job.state
            job = store.update(job_id, state=state, status_detail=status["detail"])
        return job

    def cancel_job(self, job_id):
        store = self._store()
        job = store.get(job_id)
        if job.state in {"finished", "failed", "cancellation_requested"}:
            return job
        if not job.native_job_id:
            raise PrintError("job_not_cancellable", "There is no known Spooler ID for this job. Check the print queue.")
        self.adapter.cancel_job(job.native_job_id)
        return store.update(job_id, state="cancellation_requested", status_detail="Spooler accepted cancellation. Pages already printed cannot be recalled.")
