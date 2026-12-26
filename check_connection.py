"""Check the released connector and 1C publication without a model or writes."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


VERSION = "0.3.65"
REQUIRED_TOOLS = {"find_references", "find_documents", "list_document_types", "generate_account_report"}


async def call(session, name, args):
    reply = await session.call_tool(name, args)
    if reply.is_error or reply.structured_content is None:
        message = "; ".join(item.text for item in reply.content if hasattr(item, "text"))
        raise RuntimeError(f"{name}: {message or 'The tool returned no structured result'}")
    return reply.structured_content


async def check(server, inventory_path):
    variables = {name: value for name, value in os.environ.items() if name.startswith("LEDGER_")}
    params = StdioServerParameters(command=sys.executable, args=["-B", str(server)], env=variables)
    request_timeout = int(variables.get("LEDGER_HTTP_TIMEOUT_SECONDS", "60"))
    async with asyncio.timeout(request_timeout * 3 + 30), stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            if initialized.server_info.name != "ledger-agent" or initialized.server_info.version != VERSION:
                raise RuntimeError(f"Expected LedgerAgent {VERSION}, got {initialized.server_info.name} "
                                   f"{initialized.server_info.version}")
            listing = await session.list_tools()
            names = {tool.name for tool in listing.tools}
            if not REQUIRED_TOOLS <= names:
                raise RuntimeError("The MCP tool list is incomplete")
            references = await call(session, "find_references", {"catalog_type": "Организации", "limit": 1})
            if not references["items"]:
                raise RuntimeError("No organizations are visible to the 1C account")
            documents = await call(session, "list_document_types", {"include_schema": False})
            if not documents["document_types"]:
                raise RuntimeError("No document types are visible to the 1C account")
            print(f"OK LedgerAgent {VERSION}. MCP tools: {len(names)}. Available 1C document types: "
                  f"{len(documents['document_types'])}. At least one organization is visible.")
            if inventory_path is not None:
                documents_with_schema = await call(session, "list_document_types", {"include_schema": True})
                catalogs = await call(session, "list_catalog_types", {})
                regulated = await call(session, "list_document_types", {
                    "document_type": "РегламентированныйОтчет", "include_schema": True,
                })
                describe = next(tool for tool in listing.tools if tool.name == "generate_account_report")
                report_codes = describe.input_schema["properties"]["report"]["enum"]
                inventory = {
                    "version": VERSION,
                    "tools": [tool.model_dump(mode="json", exclude_none=True, by_alias=True) for tool in listing.tools],
                    "documents": documents_with_schema["document_types"],
                    "regulated_document": regulated.get("workflows", []),
                    "catalogs": catalogs["catalog_types"],
                    "reports": [
                        (await call(session, "generate_account_report", {"report": code, "describe": True}))["requirements"]
                        for code in report_codes
                    ],
                }
                inventory_path.write_text(json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, default=Path(__file__).with_name("connector") / "server.py")
    parser.add_argument("--inventory", type=Path, help="Export metadata and tool schemas for this 1C profile")
    args = parser.parse_args()
    try:
        asyncio.run(check(args.server.resolve(), args.inventory))
    except Exception as exc:
        while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        parser.exit(1, f"LedgerAgent: {exc or type(exc).__name__}\n")


if __name__ == "__main__":
    main()
