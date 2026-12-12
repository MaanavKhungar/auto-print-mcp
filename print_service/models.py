from dataclasses import dataclass, asdict


@dataclass(frozen=True)
class PrinterInfo:
    printer_id: str
    state: str
    description: str
    is_default: bool = False

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class PrintPlan:
    printer_id: str
    document_path: str
    pages: int
    copies: int = 1
    state: str = "ready"

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class PrintSubmission:
    printer_id: str
    native_job_id: str
    state: str = "submitted"

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class TrackedJob:
    job_id: str
    request_id: str
    fingerprint: str
    printer_id: str
    document_path: str
    spool_path: str
    document_sha256: str
    pages: int
    state: str
    created_at: str
    updated_at: str
    native_job_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    status_detail: str | None = None
    replayed: bool = False

    def to_dict(self):
        data = asdict(self)
        data.pop("fingerprint")
        data.pop("spool_path")
        data["copies"] = 1
        return data
