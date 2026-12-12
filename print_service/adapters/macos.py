import os
import re
import subprocess
from pathlib import Path
from ..errors import PrintError
from ..models import PrinterInfo, PrintSubmission


class MacOSPrinterAdapter:
    """Wrap existing CUPS queues. Never install drivers or create queues."""

    def __init__(self, *, runner=subprocess.run, timeout=30):
        self._runner = runner
        self.timeout = timeout

    def _run(self, args, *, submitting=False):
        env = dict(os.environ, LC_ALL="C", LANG="C")
        try:
            return self._runner(
                args, capture_output=True, text=True, timeout=self.timeout,
                env=env, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            code = "submission_unknown" if submitting else "backend_timeout"
            message = (
                "Submission timed out; CUPS may have accepted it. Check Print Center before retrying."
                if submitting else "The macOS print service did not respond in time."
            )
            raise PrintError(code, message) from exc
        except OSError as exc:
            raise PrintError("backend_unavailable", f"Cannot run macOS printing command: {exc}") from exc

    @staticmethod
    def _detail(result):
        return (result.stderr or result.stdout or "No diagnostic output").strip()[:1000]

    def list_printers(self):
        queues = self._run(["/usr/bin/lpstat", "-p"])
        if queues.returncode:
            detail = self._detail(queues)
            if "No destinations added" in detail:
                return []
            raise PrintError("backend_unavailable", f"Cannot read macOS printer queues: {detail}")
        parsed = []
        for line in queues.stdout.splitlines():
            match = re.match(r"^printer (\S+) (.+)$", line)
            if not match:
                continue
            name, description = match.groups()
            state = "disabled" if "disabled" in description else (
                "processing" if description.startswith("now printing") else (
                    "idle" if description.startswith("is idle") else "unknown"
                )
            )
            parsed.append((name, state, description))
        if queues.stdout.strip() and not parsed:
            raise PrintError("backend_response_invalid", "Unrecognized output from macOS printer listing.")
        if not parsed:
            return []
        default = self._run(["/usr/bin/lpstat", "-d"])
        default_match = re.search(r"^system default destination: (\S+)$", default.stdout, re.M)
        if default.returncode and "no system default destination" not in self._detail(default):
            raise PrintError("backend_unavailable", f"Cannot read default printer: {self._detail(default)}")
        default_id = default_match.group(1) if default_match else None
        return [PrinterInfo(name, state, desc, name == default_id) for name, state, desc in parsed]

    def submit_pdf(self, printer_id, path):
        result = self._run([
            "/usr/bin/lp", "-d", printer_id, "-n", "1", "--", str(path),
        ], submitting=True)
        if result.returncode:
            raise PrintError("submission_failed", f"CUPS rejected the submission: {self._detail(result)}")
        match = re.search(r"^request id is (\S+)\s+\(", result.stdout, re.M)
        if not match or not re.fullmatch(re.escape(printer_id) + r"-\d+", match.group(1)):
            raise PrintError(
                "submission_unknown",
                "CUPS returned success without a recognizable job ID. Check Print Center before retrying.",
            )
        return PrintSubmission(printer_id, match.group(1))

    def get_job_status(self, printer_id, native_job_id):
        for which, state in [("not-completed", "active"), ("completed", "finished")]:
            result = self._run(["/usr/bin/lpstat", "-W", which, "-o", printer_id])
            if result.returncode:
                raise PrintError("backend_unavailable", f"Cannot read CUPS job status: {self._detail(result)}")
            if any(line.split()[0] == native_job_id for line in result.stdout.splitlines() if line.split()):
                detail = "Job is in the active CUPS queue." if state == "active" else "Job is in CUPS completed history; lpstat does not distinguish successful, cancelled or aborted jobs, and physical output is not confirmed."
                return {"state": state, "detail": detail}
        return {"state": "unknown", "detail": "Job is absent from available CUPS history. It may have been purged; completion is not inferred."}

    def cancel_job(self, native_job_id):
        if not re.fullmatch(r"[^\s/]+-\d+", native_job_id):
            raise PrintError("invalid_job_id", "Invalid native CUPS job ID.")
        result = self._run(["/usr/bin/cancel", native_job_id])
        if result.returncode:
            raise PrintError("cancellation_failed", f"CUPS did not accept cancellation: {self._detail(result)}")
