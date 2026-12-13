import sys
import unittest
from unittest.mock import patch, Mock
from pathlib import Path
from tempfile import TemporaryDirectory
from pypdf import PdfWriter


@unittest.skipUnless(sys.platform == 'win32', 'Windows only')
class WindowsTests(unittest.TestCase):
    def setUp(self):
        from print_service.adapters import windows
        self.w = windows
        self.adapter = windows.WindowsPrinterAdapter()

    def test_allowlist_and_offline(self):
        rows = [dict(pPrinterName="Other"),
                dict(pPrinterName=self.w.QUEUE, Status=0, Attributes=1024,
                     pDriverName="driver", pPortName="USB001", cJobs=0)]
        with patch.object(self.w.spool, "EnumPrinters", return_value=rows):
            result = self.adapter.list_printers()
            self.assertEqual([(p.printer_id, p.state) for p in result],
                             [(self.w.QUEUE, "disabled")])

    def test_recycled_number(self):
        with patch.object(self.w, "spool") as spool:
            spool.GetJob.return_value = {"pDocument": "Other"}
            with self.assertRaises(self.w.PrintError):
                self.adapter.cancel_job("10:MCP-old")
            spool.SetJob.assert_not_called()
            spool.ClosePrinter.assert_called_once()

    def test_simulated_submission(self):
        with TemporaryDirectory() as folder, patch.object(self.w, "printer_dc") as create, \
                patch.object(self.w, "_gdi") as gdi, patch.object(self.w.ImageWin, "Dib") as dib:
            path = Path(folder) / "sample.pdf"
            writer = PdfWriter()
            writer.add_blank_page(595, 842)
            writer.write(path)
            create.return_value.GetDeviceCaps.side_effect = [4800, 6600]
            gdi.StartDocW.return_value = 12
            result = self.adapter.submit_pdf(self.w.QUEUE, path)
            self.assertTrue(result.native_job_id.startswith("12:MCP-"))
            dib.return_value.draw.assert_called_once()
            create.return_value.EndDoc.assert_called_once()
