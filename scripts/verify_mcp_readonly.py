"""Connect to the production server over stdio with physical actions disabled."""
import asyncio
from datetime import timedelta
import json
from pathlib import Path
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    root = Path(__file__).resolve().parents[1]
    output = root / "artifacts/mcp-tracking"
    output.mkdir(parents=True, exist_ok=True)
    parameters = StdioServerParameters(command=sys.executable, args=["-m", "print_service.mcp_server", "--read-only", "--data-dir", str(root / "data")])
    evidence = {"physical_print_jobs_submitted": False, "server_read_only": True}
    with (output / "server-stderr.log").open("w") as stderr:
        async with stdio_client(parameters, errlog=stderr) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=30)) as client:
                await client.initialize()
                tools = await client.list_tools()
                evidence["tools"] = [t.model_dump(mode="json", exclude_none=True) for t in tools.tools]
                for name, args in [
                    ("list_printers", {}),
                    ("validate_pdf", {"document_path": str(root / "artifacts/printer-tests/print-test-1.pdf"), "printer_id": "Brother_DCP_L2520D_series"}),
                    ("list_print_jobs", {}),
                    ("print_pdf", {"document_path": str(root / "artifacts/printer-tests/print-test-1.pdf"), "request_id": "read-only-verification"}),
                ]:
                    result = await client.call_tool(name, args)
                    evidence[name] = result.model_dump(mode="json", exclude_none=True)
                    if name == "print_pdf":
                        assert result.isError and result.structuredContent["error"]["code"] == "read_only_mode"
                    else:
                        assert not result.isError, result
                assert evidence["validate_pdf"]["structuredContent"]["state"] == "ready"
    (output / "live-mcp-verification.json").write_text(json.dumps(evidence, indent=2))
    print("Production MCP server: tool discovery, real queue listing, PDF validation, job listing and read-only enforcement passed. Nothing printed.")


if __name__ == "__main__":
    asyncio.run(main())
