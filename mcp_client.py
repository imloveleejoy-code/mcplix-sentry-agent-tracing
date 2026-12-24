"""Minimal MCP Streamable HTTP (JSON-RPC 2.0) client — Python standard library only.

Speaks to the live MCPlix MCP servers:
  * https://invoice-receipt-qa-mcp.onrender.com/mcp   (audit_invoice_math, ...)
  * https://cs-review-qa-mcp.onrender.com/mcp         (audit_cs_reply, ...)

Every call is a real HTTPS POST of a JSON-RPC 2.0 request. No mock, no cache.
`arguments` is passed through as-is (any JSON value) so the harness can also
reproduce a malformed tool call and let the live server reject it.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

DEFAULT_TIMEOUT = 120
# Characters of tool output kept as the raw response text (evidence snapshots and
# the text echoed back to the model). Receipts larger than this are truncated,
# which makes the recorded v1 token count a conservative floor — the two big
# receipts are ~6.2 kB and ~5.5 kB, so the true v1 cost is slightly higher.
ECHO_LIMIT = 4000
USER_AGENT = "mcplix-agent-tracing-demo/1.0 (Sentry Agent Tracing Challenge)"


@dataclass
class ToolCallResult:
    ok: bool                       # JSON-RPC result present
    latency_ms: float              # wall time of the HTTPS POST, milliseconds
    http_status: int | None
    payload: dict | None = None    # structuredContent receipt when ok
    is_error_receipt: bool = False # receipt.isError (deterministic tool error)
    rpc_error: dict | None = None  # JSON-RPC error object
    raw_text: str = ""
    request: dict = field(default_factory=dict)
    response: dict | None = None


def _post(url: str, body: dict, timeout: int = DEFAULT_TIMEOUT) -> tuple[int, str, dict]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:  # 4xx/5xx still carries a JSON-RPC body
        status = exc.code
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        raw = exc.read().decode("utf-8", errors="replace")

    if "text/event-stream" in ctype:
        # Streamable HTTP may answer as SSE: collect the JSON-RPC payload from data: lines.
        for line in raw.splitlines():
            if line.startswith("data:"):
                try:
                    return status, line[5:].strip(), {"sse": True}
                except Exception:  # pragma: no cover
                    continue
    return status, raw, {"content_type": ctype}


def _rpc(url: str, method: str, params: dict | None, rid: int, timeout: int = DEFAULT_TIMEOUT):
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    status, raw, meta = _post(url, body, timeout=timeout)
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = None
    return status, parsed, raw, meta


def initialize(url: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """MCP initialize handshake (stateless server: no session id is kept)."""
    status, parsed, raw, _ = _rpc(
        url,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "mcplix-agent-tracing-demo", "version": "1.0.0"},
        },
        1,
        timeout=timeout,
    )
    if not parsed or "result" not in parsed:
        raise RuntimeError(f"initialize failed ({status}): {raw[:300]}")
    return parsed["result"]


def list_tools(url: str, timeout: int = DEFAULT_TIMEOUT) -> list[dict]:
    status, parsed, raw, _ = _rpc(url, "tools/list", {}, 2, timeout=timeout)
    if not parsed or "result" not in parsed:
        raise RuntimeError(f"tools/list failed ({status}): {raw[:300]}")
    return parsed["result"]["tools"]


def call_tool(
    url: str,
    name: str,
    arguments: Any,
    rid: int = 3,
    timeout: int = DEFAULT_TIMEOUT,
) -> ToolCallResult:
    """Call a live MCP tool and time the real HTTPS round trip."""
    request = {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    t0 = time.perf_counter()
    status, raw, _meta = _post(url, request, timeout=timeout)
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = None
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    if not isinstance(parsed, dict):
        return ToolCallResult(ok=False, latency_ms=latency_ms, http_status=status,
                              rpc_error={"code": None, "message": raw[:400]},
                              raw_text=raw[:ECHO_LIMIT], request=request, response=None)

    if "error" in parsed:
        return ToolCallResult(ok=False, latency_ms=latency_ms, http_status=status,
                              rpc_error=parsed["error"], raw_text=raw[:ECHO_LIMIT],
                              request=request, response=parsed)

    result = parsed.get("result") or {}
    payload = result.get("structuredContent")
    if payload is None:
        # fall back to the text content block
        try:
            payload = json.loads(result["content"][0]["text"])
        except Exception:
            payload = None
    return ToolCallResult(
        ok=True,
        latency_ms=latency_ms,
        http_status=status,
        payload=payload,
        is_error_receipt=bool(result.get("isError")),
        raw_text=raw[:ECHO_LIMIT],
        request=request,
        response=parsed,
    )
