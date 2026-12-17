"""Offline fixture demonstration. No LLM, network, customer data, or live service.

Install an appropriate pinned MCP Python SDK (tested with 1.29.0) and
jsonschema (tested with 4.26.0). Default mode uses handwritten teaching
schemas, NOT OHI-generated output. Generate the actual schemas with OHI
as described in the article and add --generated to test them instead.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path
from jsonschema import FormatChecker, ValidationError, validate
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool

ROOT = Path(__file__).resolve().parent
VERSION = "1.0.0"
TOOL = "lookup_shipment"
# Handwritten teaching fixtures. Replace with reviewed generator output.
REQUEST_FIXTURE = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {"order_id": {"type": "string"}},
    "required": ["order_id"], "additionalProperties": False,
}
PROPERTIES = {
    field: {"type": "string"}
    for field in ("order_id", "shipment_id", "observed_status",
                  "observed_at", "evidence_ref", "model_version")
}
PROPERTIES["observed_status"]["enum"] = [
    "IN_TRANSIT", "DELIVERED", "EXCEPTION", "UNKNOWN"
]
PROPERTIES["observed_at"]["format"] = "date-time"
OBSERVATION_FIXTURE = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object", "properties": PROPERTIES,
    "required": list(PROPERTIES), "additionalProperties": False,
}
OBSERVATION = {
    "order_id": "ORD-1042", "shipment_id": "SHP-7001",
    "observed_status": "EXCEPTION",
    "observed_at": "2026-12-18T00:00:00Z",
    "evidence_ref": "fixture:shipment/SHP-7001",
    "model_version": VERSION,
}
# Represents a pre-authenticated, fixed demo principal. NEVER accept a
# caller identity or replace authorization from user/model arguments.
ALLOWED_ORDERS = {"ORD-1042"}

def contracts(generated=False):
    if generated:
        return tuple(json.loads((ROOT / name).read_text()) for name in
                     ("request.schema.json", "observation.schema.json"))
    return REQUEST_FIXTURE, OBSERVATION_FIXTURE

def lookup(args, request_schema, output_schema):
    validate(args, request_schema, format_checker=FormatChecker())
    if args["order_id"] not in ALLOWED_ORDERS:
        raise PermissionError("Order unavailable to demo principal")
    result = dict(OBSERVATION)
    validate(result, output_schema, format_checker=FormatChecker())
    return result

def receive_handoff(payload, output_schema):
    """Deterministic receiver, not an autonomous agent or policy engine."""
    validate(payload, output_schema, format_checker=FormatChecker())
    if payload["model_version"] != VERSION:
        return "REJECT_VERSION"
    if payload["order_id"] not in ALLOWED_ORDERS:
        return "REJECT_ACCESS"
    # Re-read the authoritative fixture using the receiving principal.
    # Real implementation would use a scoped, live service and check freshness.
    if any(payload[field] != OBSERVATION[field] for field in OBSERVATION):
        return "REJECT_EVIDENCE"
    if payload["observed_status"] == "EXCEPTION":
        return "REVIEW_REQUIRED"
    return "OBSERVATION_CONFIRMED"

def server_for(generated):
    request_schema, output_schema = contracts(generated)
    server = Server("ontology-contract-demo")

    @server.list_tools()
    async def list_tools():
        return [Tool(name=TOOL, description="Read a shipment observation",
                     inputSchema=request_schema, outputSchema=output_schema)]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name != TOOL:
            raise ValueError("Unknown tool")
        return lookup(arguments, request_schema, output_schema)

    return server

async def serve(generated):
    server = server_for(generated)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())

async def test(generated):
    request_schema, output_schema = contracts(generated)
    flags = ["--generated"] if generated else []
    params = StdioServerParameters(command=sys.executable, args=[
        str(Path(__file__).resolve()), "--mcp-server", *flags
    ])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert len(tools) == 1 and tools[0].name == TOOL
            assert tools[0].inputSchema == request_schema
            assert tools[0].outputSchema == output_schema
            result = await session.call_tool(TOOL, {"order_id": "ORD-1042"})
            assert not result.isError
            assert result.structuredContent == OBSERVATION
            assert receive_handoff(result.structuredContent, output_schema) == "REVIEW_REQUIRED"
            print("PASS valid MCP call -> REVIEW_REQUIRED (read-only)")
            wrong_type = await session.call_tool(TOOL, {"order_id": 1042})
            assert wrong_type.isError
            print("PASS invalid input -> schema rejection")
            denied = await session.call_tool(TOOL, {"order_id": "ORD-9999"})
            assert denied.isError
            print("PASS unknown / unauthorized order -> access rejection")
            stale = {**result.structuredContent, "model_version": "0.9.0"}
            assert receive_handoff(stale, output_schema) == "REJECT_VERSION"
            print("PASS stale model version -> handoff rejection")
            false_claim = {**result.structuredContent, "observed_status": "DELIVERED"}
            assert receive_handoff(false_claim, output_schema) == "REJECT_EVIDENCE"
            print("PASS schema-valid false observation -> evidence rejection")
            bad_status = {**result.structuredContent, "observed_status": "ARRIVED"}
            try:
                receive_handoff(bad_status, output_schema)
            except ValidationError:
                print("PASS unknown status -> handoff schema rejection")
            else:
                raise AssertionError("Expected a validation error")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--generated", action="store_true")
    parser.add_argument("--mcp-server", action="store_true")
    args = parser.parse_args()
    asyncio.run(serve(args.generated) if args.mcp_server else test(args.generated))
