from contextlib import asynccontextmanager
import asyncio
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from pypdf import PdfWriter
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class MCPProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pdf = self.root / "test.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        with self.pdf.open("wb") as f:
            writer.write(f)

    @asynccontextmanager
    async def session(self, *, read_only=False):
        args = [str(Path(__file__).with_name("mcp_fixture.py")), str(self.root)]
        if read_only:
            args.append("--read-only")
        parameters = StdioServerParameters(command=sys.executable, args=args)
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=20)) as session:
                await session.initialize()
                yield session

    async def test_discovery_validation_and_read_only_enforcement(self):
        async with self.session(read_only=True) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual({t.name for t in tools}, {"test_connection", "get_printer_status", "list_printers", "validate_pdf", "print_pdf", "list_print_jobs", "get_print_job", "cancel_print_job"})
            print_tool = next(t for t in tools if t.name == "print_pdf")
            self.assertIn("request_id", print_tool.inputSchema["required"])
            self.assertTrue(print_tool.annotations.destructiveHint)
            connection = await client.call_tool("test_connection", {})
            self.assertTrue(connection.structuredContent["connected"])
            self.assertFalse(connection.structuredContent["printing_enabled"])
            self.assertFalse(connection.structuredContent["printer_checked"])
            status = await client.call_tool("get_printer_status", {})
            self.assertEqual(status.structuredContent["printer_id"], "FakePrinter")
            self.assertEqual(status.structuredContent["state"], "idle")
            self.assertFalse(status.structuredContent["physical_connection_verified"])
            missing = await client.call_tool("get_printer_status", {"printer_id":"missing"})
            self.assertTrue(missing.isError)
            self.assertEqual(missing.structuredContent["error"]["code"], "printer_not_found")
            printers = await client.call_tool("list_printers", {})
            self.assertFalse(printers.isError)
            self.assertEqual(printers.structuredContent["items"][0]["printer_id"], "FakePrinter")
            plan = await client.call_tool("validate_pdf", {"document_path": str(self.pdf)})
            self.assertEqual(plan.structuredContent["state"], "ready")
            denied = await client.call_tool("print_pdf", {"document_path": str(self.pdf), "request_id": "denied"})
            self.assertTrue(denied.isError)
            self.assertEqual(denied.structuredContent["error"]["code"], "read_only_mode")
        self.assertFalse((self.root / "fake-submissions.log").exists())

    async def test_print_replay_restart_status_cancellation_and_errors(self):
        args = {"document_path": str(self.pdf), "request_id": "protocol-request"}
        async with self.session() as client:
            first = await client.call_tool("print_pdf", args)
            self.assertFalse(first.isError)
            job_id = first.structuredContent["job_id"]
            again = await client.call_tool("print_pdf", args)
            self.assertEqual(again.structuredContent["job_id"], job_id)
            self.assertTrue(again.structuredContent["replayed"])
            status = await client.call_tool("get_print_job", {"job_id": job_id})
            self.assertEqual(status.structuredContent["state"], "active")
            jobs = await client.call_tool("list_print_jobs", {})
            self.assertEqual(len(jobs.structuredContent["items"]), 1)
            cancel = await client.call_tool("cancel_print_job", {"job_id": job_id})
            self.assertEqual(cancel.structuredContent["state"], "cancellation_requested")
            await client.call_tool("cancel_print_job", {"job_id": job_id})
            conflict = await client.call_tool("print_pdf", {**args, "printer_id": "FakePrinter"})
            self.assertTrue(conflict.isError)
            self.assertEqual(conflict.structuredContent["error"]["code"], "request_conflict")
            bad = await client.call_tool("get_print_job", {"job_id": "not-owned"})
            self.assertTrue(bad.isError)
        async with self.session() as client:
            replay = await client.call_tool("print_pdf", args)
            self.assertTrue(replay.structuredContent["replayed"])
            self.assertEqual(replay.structuredContent["job_id"], job_id)
        self.assertEqual((self.root / "fake-submissions.log").read_text().splitlines(), ["submitted"])
        self.assertEqual((self.root / "fake-cancellations.log").read_text().splitlines(), ["FakePrinter-42"])

    async def test_two_independent_server_processes_deduplicate(self):
        async def submit():
            async with self.session() as client:
                result = await client.call_tool("print_pdf", {"document_path": str(self.pdf), "request_id": "cross-process"})
                self.assertFalse(result.isError)
                return result.structuredContent["job_id"]
        a, b = await asyncio.gather(submit(), submit())
        self.assertEqual(a, b)
        self.assertEqual((self.root / "fake-submissions.log").read_text().splitlines(), ["submitted"])
