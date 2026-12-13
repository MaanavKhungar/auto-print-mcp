import sys
from .adapters.macos import MacOSPrinterAdapter
from .errors import PrintError
from .service import PrintService
from .storage import JobStore


def create_service(data_dir=None):
    if sys.platform == "win32":
        from .adapters.windows import WindowsPrinterAdapter
        return PrintService(WindowsPrinterAdapter(), store=JobStore(data_dir))
    if sys.platform != "darwin":
        raise PrintError("unsupported_platform", "Requires Windows or macOS.")
    return PrintService(MacOSPrinterAdapter(), store=JobStore(data_dir))
