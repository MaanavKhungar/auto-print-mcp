import sys
from .adapters.macos import MacOSPrinterAdapter
from .errors import PrintError
from .service import PrintService
from .storage import JobStore


def create_service(data_dir=None):
    if sys.platform != "darwin":
        raise PrintError("unsupported_platform", "Only the macOS adapter is implemented so far.")
    return PrintService(MacOSPrinterAdapter(), store=JobStore(data_dir))
