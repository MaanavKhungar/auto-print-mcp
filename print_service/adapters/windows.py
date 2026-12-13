"""Windows GDI adapter restricted to one local printer queue."""
import ctypes as ct
from ctypes import wintypes as wt
from threading import Lock
from uuid import uuid4
import win32print as spool
import win32ui
import win32gui
import pypdfium2 as pdfium
from PIL import ImageWin
from ..errors import PrintError
from ..models import PrinterInfo, PrintSubmission

QUEUE = "Brother DCP-L2520D series"
_render_lock = Lock()  # PDFium is not thread safe.


class DocInfo(ct.Structure):
    _fields_ = [("size", ct.c_int), ("name", wt.LPCWSTR), ("output", wt.LPCWSTR),
                ("datatype", wt.LPCWSTR), ("flags", wt.DWORD)]


_gdi = ct.WinDLL("gdi32", use_last_error=True)
_gdi.StartDocW.argtypes = [wt.HDC, ct.POINTER(DocInfo)]
_gdi.StartDocW.restype = ct.c_int


def render(page, dc):
    w, h = page.get_size()
    width, height = [dc.GetDeviceCaps(i) for i in (8, 10)]
    if min(w, h, width, height) <= 0:
        raise PrintError("invalid_pdf", "Invalid page dimensions.")
    scale = min(width / w, height / h)
    x, y = int((width - w * scale)/2), int((height - h * scale)/2)
    bitmap = page.render(scale=min(scale, 3200 / max(w, h)), grayscale=True)
    try:
        return ImageWin.Dib(bitmap.to_pil().convert("RGB")), (x, y, width-x, height-y)
    finally:
        bitmap.close()


def printer_dc():
    dc = win32ui.CreateDC()
    try:
        dc.CreatePrinterDC(QUEUE)
    except win32ui.error:
        # Some Windows class drivers fail cold initialization (error 122).
        # Initialize GDI with a disposable DC. Never start a job on that DC.
        win32gui.DeleteDC(win32gui.CreateDC("WINSPOOL", "Microsoft Print to PDF", None))
        dc = win32ui.CreateDC()
        dc.CreatePrinterDC(QUEUE)
    return dc


class WindowsPrinterAdapter:
    def list_printers(self):
        try:
            for p in spool.EnumPrinters(spool.PRINTER_ENUM_LOCAL, None, 2):
                if p["pPrinterName"] != QUEUE:
                    continue
                status = p["Status"]
                blocked = status & (1 | 2 | 8 | 16 | 128 | 4096 | 1048576) or p["Attributes"] & spool.PRINTER_ATTRIBUTE_WORK_OFFLINE
                state = "disabled" if blocked else ("processing" if p["cJobs"] else "idle")
                return [PrinterInfo(QUEUE, state, f"{p['pDriverName']} on {p['pPortName']}, status {status}, offline {bool(p['Attributes'] & spool.PRINTER_ATTRIBUTE_WORK_OFFLINE)}", True)]
            return []
        except Exception as exc:
            raise PrintError("backend_unavailable", "Cannot read Windows queues.") from exc

    def submit_pdf(self, printer_id, path):
        if printer_id != QUEUE:
            raise PrintError("printer_not_found", "Queue not enabled.")
        with _render_lock:
            dc = None
            started = False
            try:
                dc = printer_dc()
                name = "MCP-" + uuid4().hex
                info = DocInfo(ct.sizeof(DocInfo), name, None, None, 0)
                with pdfium.PdfDocument(str(path)) as doc:
                    for i in range(len(doc)):
                        page = doc[i]
                        try:
                            dib, rect = render(page, dc)
                        finally:
                            page.close()
                        if not started:
                            number = _gdi.StartDocW(dc.GetHandleOutput(), ct.byref(info))
                            if number <= 0:
                                raise OSError("StartDoc failed")
                            started = True
                        dc.StartPage()
                        dib.draw(dc.GetHandleOutput(), rect)
                        dc.EndPage()
                if not started:
                    raise ValueError("Empty PDF")
                dc.EndDoc()
                return PrintSubmission(QUEUE, f"{number}:{name}")
            except Exception as exc:
                if started:
                    try:
                        dc.AbortDoc()
                    except Exception:
                        pass
                    raise PrintError("submission_unknown", "Check Windows queue before retrying.") from exc
                raise PrintError("submission_failed", "Could not prepare Windows job.") from exc
            finally:
                if dc is not None:
                    dc.DeleteDC()

    def _lookup(self, native_id, cancel=False):
        number, name = native_id.split(":", 1)
        try:
            handle = spool.OpenPrinter(QUEUE)
            try:
                job = spool.GetJob(handle, int(number), 1)
                if job["pDocument"] != name:
                    return None  # Spooler IDs can be reused.
                if cancel:
                    spool.SetJob(handle, int(number), 0, None, spool.JOB_CONTROL_CANCEL)
                return job
            finally:
                spool.ClosePrinter(handle)
        except Exception as exc:
            if getattr(exc, "winerror", None) in (2, 87):
                return None
            raise PrintError("backend_unavailable", "Windows job operation failed.") from exc

    def get_job_status(self, printer_id, native_job_id):
        job = self._lookup(native_job_id)
        if not job:
            return {"state": "unknown", "detail": "No matching job retained by Windows."}
        finished = job["Status"] & (spool.JOB_STATUS_PRINTED | spool.JOB_STATUS_COMPLETE)
        return {"state": "finished" if finished else "active",
                "detail": f"Windows job status {job['Status']}. Physical output unconfirmed."}

    def cancel_job(self, native_job_id):
        if not self._lookup(native_job_id, cancel=True):
            raise PrintError("cancellation_failed", "No matching Windows job.")
