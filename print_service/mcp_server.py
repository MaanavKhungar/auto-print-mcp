"""Local stdio MCP server. No HTTP listener or startup print actions."""
import argparse
import json
from datetime import datetime, timezone
from importlib.metadata import version
import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from .errors import PrintError
from .factory import create_service


def create_server(service, *, read_only=False, remote_documents=None, **server_options):
    server = FastMCP("MCP Printer", instructions="Use explicit user intent for printing. Reuse request_id, PDF contents and printer selection on retries. A fresh ID means another copy. Upload attached PDFs first when upload_pdf is available; otherwise use a local PDF path. A job ID does not confirm physical printing.", **server_options)
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

    async def call(fn, *args, write_action=False, **kwargs):
        try:
            if write_action and read_only:
                raise PrintError("read_only_mode", "This server is read-only; printing and cancellation are disabled.")
            value = await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))
            payload = {"items": [item.to_dict() for item in value]} if isinstance(value, list) else (value if isinstance(value, dict) else value.to_dict())
            if remote_documents is not None:
                for item in payload.get("items", [payload]):
                    item.pop("document_path", None)
            error = payload.get("state") in {"failed", "submission_unknown"}
        except PrintError as exc:
            payload, error = {"error": exc.to_dict()}, True
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))], structuredContent=payload, isError=error)

    @server.tool(annotations=read)
    async def test_connection() -> CallToolResult:
        """Verify this call reached the local MCP service. Never prints or accesses the printer. Success through a remote connection also verifies that request's relay and authentication path."""
        payload={"connected": True, "service": "MCP Printer", "version": version("mcp-printer-service"),
                 "checked_at": datetime.now(timezone.utc).isoformat(), "read_only": read_only,
                 "printing_enabled": not read_only, "printer_checked": False}
        return CallToolResult(content=[TextContent(type="text",text=json.dumps(payload))],structuredContent=payload)

    @server.tool(annotations=read)
    async def get_printer_status(printer_id: str | None = None) -> CallToolResult:
        """Read the selected/default OS printer queue without printing. Queue state does not prove physical USB connectivity, power, paper or toner."""
        return await call(service.get_printer_status, printer_id)

    @server.tool(annotations=read)
    async def list_printers() -> CallToolResult:
        """List configured printer queues and the default. Does not print."""
        return await call(service.list_printers)

    if remote_documents is None:
        @server.tool(annotations=read)
        async def validate_pdf(document_path: str, printer_id: str | None = None) -> CallToolResult:
            """Validate a local PDF and queue without submitting or reserving a job."""
            return await call(service.prepare_pdf, document_path, printer_id)

        @server.tool(annotations=write)
        async def print_pdf(document_path: str, request_id: str, printer_id: str | None = None) -> CallToolResult:
            """Physically print one copy. REQUIRED request_id must be reused on retries; new IDs print again. Returns a persistent application job ID and spooler ID if known. In-progress or uncertain jobs are never resubmitted automatically."""
            return await call(service.submit_pdf, document_path, printer_id, request_id=request_id, write_action=True)

    else:
        from pydantic import BaseModel, Field, ConfigDict
        class PDFFile(BaseModel):
            model_config = ConfigDict(extra="forbid")
            download_url: str = Field(max_length=8192)
            file_id: str = Field(max_length=512)
            mime_type: str = Field(default="", max_length=128)
            file_name: str = Field(default="", max_length=512)

        @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
                     meta={"openai/fileParams": ["file"]})
        async def upload_pdf(file: PDFFile) -> CallToolResult:
            """Copy an attached PDF using the host-provided file reference. Never invent download_url/file_id or substitute sandbox:/mnt/data, chat_upload, or a browser-only link. If no downloadable reference is available, ask the user to reattach the PDF. Returns document_id; never prints."""
            try:
                if read_only:
                    raise PrintError("read_only_mode", "Uploads are disabled in read-only mode.")
                payload = await remote_documents.receive(file.download_url)
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))], structuredContent=payload)
            except PrintError as exc:
                payload = {"error": exc.to_dict()}
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))], structuredContent=payload, isError=True)

        @server.tool(annotations=write)
        async def print_document(document_id: str, request_id: str, printer_id: str | None = None) -> CallToolResult:
            """Print an uploaded PDF once. Reuse request_id on retries. A new ID prints again."""
            try:
                path = remote_documents.path(document_id)
            except PrintError as exc:
                payload = {"error": exc.to_dict()}
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))], structuredContent=payload, isError=True)
            return await call(service.submit_pdf, path, printer_id, request_id=request_id, write_action=True)

    @server.tool(annotations=read)
    async def list_print_jobs(limit: int = 20) -> CallToolResult:
        """List recent service-owned records, including failed and uncertain submissions."""
        return await call(service.list_jobs, limit)

    @server.tool(annotations=read)
    async def get_print_job(job_id: str, refresh: bool = True) -> CallToolResult:
        """Read a service job, optionally refreshing queue status. Finished does not prove physical printing."""
        return await call(service.get_job, job_id, refresh=refresh)

    @server.tool(annotations=write)
    async def cancel_print_job(job_id: str) -> CallToolResult:
        """Attempt cancellation of a service-owned job. Already printed pages cannot be recalled."""
        return await call(service.cancel_job, job_id, write_action=True)

    return server


def main():
    parser = argparse.ArgumentParser(description="Local MCP Printer stdio server")
    parser.add_argument("--data-dir", help="SQLite database and retained PDF directory")
    parser.add_argument("--read-only", action="store_true", help="Disable print and cancellation tools")
    args = parser.parse_args()
    create_server(create_service(args.data_dir), read_only=args.read_only).run(transport="stdio")


if __name__ == "__main__":
    main()
