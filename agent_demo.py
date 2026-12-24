#!/usr/bin/env python3
"""MCPlix x Sentry Agent Tracing — Before / After experiment harness.

One vendor invoice, one outbound reply, two agent profiles:

  before_v1  "MCPlix Invoice Agent v1"  — freeform arguments, blind retries,
             no receipt discipline. Ends with a confident answer that
             contradicts the tool receipts ("it lied").
  after_v2   "MCPlix Receipt Guard v2"  — typed arguments, pre-flight schema
             check, one call per tool, answers only from the receipt, and
             distils the receipt before the next model turn.

WHAT IS REAL AND WHAT IS NOT (honest disclosure)
  * Tool calls are REAL HTTPS JSON-RPC 2.0 requests to the live, production
    MCPlix MCP servers (Streamable HTTP): invoice-receipt-qa-mcp.onrender.com
    and cs-review-qa-mcp.onrender.com. Latencies and receipts are measured.
  * Model calls are NOT a paid LLM API. To keep the challenge at $0 spend, the
    three `gen_ai.chat` steps per run are produced by a deterministic local
    replay policy ("mcplix-replay-1"). Token counts are cl100k_base tokenizer
    counts (tiktoken) of the exact text each chat step would send and receive.
  * Spans follow Sentry's Agent Tracing span conventions: gen_ai.invoke_agent,
    gen_ai.chat, gen_ai.execute_tool with gen_ai.* attributes.

Usage:
    python agent_demo.py                 # run both profiles, send spans
    python agent_demo.py --no-sentry     # dry run: no spans are sent
    python agent_demo.py --out evidence  # evidence directory
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import fixtures as fx  # noqa: E402
import mcp_client  # noqa: E402

MODEL = "mcplix-replay-1"
PROVIDER = "mcplix-local-replay"
RELEASE = "mcplix-agent-tracing-demo@1.0.0"
ENVIRONMENT = "demo"

SERVERS = {
    "invoice": "https://invoice-receipt-qa-mcp.onrender.com/mcp",
    "cs": "https://cs-review-qa-mcp.onrender.com/mcp",
}

TOOL_DESCRIPTIONS = {
    "audit_invoice_math": "Decimal-exact invoice math audit with a one-line fix per discrepancy",
    "audit_cs_reply": "Audit a customer-service / reply draft before it is sent",
}

try:  # real tokenizer counts when tiktoken is installed (pip install tiktoken)
    import tiktoken

    _ENC = tiktoken.get_encoding("cl100k_base")
    TOKENIZER = "tiktoken/cl100k_base"

    def count_tokens(text: str) -> int:
        return len(_ENC.encode(text))

except Exception:  # pragma: no cover — fallback estimate
    TOKENIZER = "estimate(chars/4)"

    def count_tokens(text: str) -> int:
        return max(1, round(len(text) / 4))


# ---------------------------------------------------------------------------
# Sentry SDK init — the DSN is never committed; read from env or .env
# ---------------------------------------------------------------------------
def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def load_dsn(repo_dir: Path | None = None) -> str | None:
    repo_dir = repo_dir or HERE
    dsn = os.environ.get("SENTRY_DSN")
    if dsn:
        return dsn
    return _parse_env_file(repo_dir / ".env").get("SENTRY_DSN")


def init_sentry(dsn: str) -> None:
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        release=RELEASE,
        environment=ENVIRONMENT,
        traces_sample_rate=1.0,
        # gen_ai input/output messages are attached by this harness itself.
        default_integrations=False,
        auto_enabling_integrations=False,
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    )


# ---------------------------------------------------------------------------
# Sentry helpers
# ---------------------------------------------------------------------------
def compact_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class NullSpan:
    """Stand-in used with --no-sentry."""

    trace_id = None
    span_id = None
    status = "ok"

    def set_attribute(self, key, value):  # noqa: D401
        pass

    def set_attributes(self, attrs):
        pass


def open_span(sentry_on: bool, name: str, attributes: dict):
    if not sentry_on:
        return contextlib.nullcontext(NullSpan())
    import sentry_sdk

    return sentry_sdk.start_span(name=name, attributes=attributes)


def receipt_verdict(payload: dict | None):
    if not isinstance(payload, dict):
        return None
    if payload.get("verdict") is not None:
        return payload.get("verdict")
    return (payload.get("result") or {}).get("verdict")


def receipt_score(payload: dict | None):
    if not isinstance(payload, dict):
        return None
    if payload.get("score") is not None:
        return payload.get("score")
    return (payload.get("result") or {}).get("score")


def receipt_issues(payload: dict | None) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("issues"), list):
        return payload["issues"] or []
    res = payload.get("result") or {}
    return res.get("issues") or []


def distill_invoice_receipt(payload: dict | None) -> dict:
    """v2 context manager: keep what the answer needs, drop boilerplate
    (rules dictionary, upgrade pitch, free_taste, full echo of the input)."""
    if not isinstance(payload, dict):
        return {"error": "no receipt"}
    if payload.get("status") == "error":
        err = payload.get("error") or {}
        return {"tool": payload.get("tool"), "status": payload.get("status"),
                "error": {"code": err.get("code"), "message": err.get("message"),
                          "field": err.get("field")}}
    res = payload.get("result") or {}
    return {
        "tool": payload.get("tool"),
        "status": payload.get("status"),
        "verdict": payload.get("verdict"),
        "score": payload.get("score"),
        "issues": [
            {k: i.get(k) for k in ("rule_id", "code", "severity", "field", "stated",
                                    "expected", "difference", "message", "fix")}
            for i in receipt_issues(payload)
        ],
        "fix_summary": payload.get("fix_summary"),
        "computed_subtotal": res.get("computed_subtotal"),
        "expected_tax": res.get("expected_tax"),
        "computed_total": res.get("computed_total"),
        "stated_total": res.get("stated_total"),
        "total_difference": res.get("total_difference"),
    }


def distill_cs_receipt(payload: dict | None) -> dict:
    if not isinstance(payload, dict):
        return {"error": "no receipt"}
    res = payload.get("result") or {}
    return {
        "tool": payload.get("tool"),
        "status": payload.get("status"),
        "verdict": res.get("verdict"),
        "score": res.get("score"),
        "issues": [
            {k: i.get(k) for k in ("rule_id", "code", "severity", "pii_type", "message", "suggestion")}
            for i in (res.get("issues") or [])
        ],
        "pii_detected": res.get("pii_detected"),
        "missing_elements": res.get("missing_elements"),
        "top_fix": res.get("top_fix"),
        "summary": res.get("summary"),
    }


# ---------------------------------------------------------------------------
# Agent run recorder
# ---------------------------------------------------------------------------
class AgentRun:
    def __init__(self, *, version: str, agent_name: str, system_instructions: str,
                 tool_defs_text: str, conv_id: str, sentry_on: bool,
                 evidence_dir: Path, timeout: int = 120):
        self.version = version
        self.agent_name = agent_name
        self.system_instructions = system_instructions
        self.tool_defs_text = tool_defs_text
        self.conv_id = conv_id
        self.sentry_on = sentry_on
        self.evidence_dir = evidence_dir
        self.timeout = timeout

        self.history: list[dict] = [{
            "role": "user",
            "parts": [text_part(fx.USER_TASK)],
        }]
        self.steps: list[dict] = []
        self.chat_seq = 0
        self.tool_seq = 0
        self.tool_call_seq = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.tool_wall_ms = 0.0
        self.tool_errors = 0
        self.tool_result_bytes_sent = 0
        self.tool_result_bytes_full = 0
        self.agent_span = None

    # -- chat step ---------------------------------------------------------
    def chat(self, policy, finish_reason: str, note: str = "") -> dict:
        """Run one scripted model turn (gen_ai.chat span).

        `policy(history) -> list[parts]` is the deterministic replay policy:
        it is given the exact message history a model would receive and
        returns the assistant message parts.
        """
        self.chat_seq += 1
        step_no = self.chat_seq
        in_messages = list(self.history)
        input_text = "\n".join([
            self.system_instructions,
            self.tool_defs_text,
            compact_json(in_messages),
        ])
        input_tokens = count_tokens(input_text)

        t0 = time.perf_counter()
        parts = policy(in_messages)
        assistant_msg = {"role": "assistant", "parts": parts}
        out_text = compact_json(assistant_msg)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        output_tokens = count_tokens(out_text)

        attrs = {
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": MODEL,
            "gen_ai.response.model": MODEL,
            "gen_ai.response.id": f"replay-{self.version}-{step_no:02d}",
            "gen_ai.provider.name": PROVIDER,
            "gen_ai.agent.name": self.agent_name,
            "gen_ai.system_instructions": self.system_instructions[:20000],
            "gen_ai.tool.definitions": self.tool_defs_text[:60000],
            "gen_ai.input.messages": compact_json(in_messages)[:60000],
            "gen_ai.output.messages": compact_json([assistant_msg])[:20000],
            "gen_ai.response.finish_reasons": json.dumps([finish_reason]),
            "gen_ai.usage.input_tokens": input_tokens,
            "gen_ai.usage.output_tokens": output_tokens,
            "gen_ai.usage.total_tokens": input_tokens + output_tokens,
            "gen_ai.conversation.id": self.conv_id,
            "mcplix.agent.version": self.version,
            "mcplix.chat.step": step_no,
            "mcplix.chat.model_is_local_replay": True,
        }
        with open_span(self.sentry_on, f"chat {MODEL}", attrs) as span:
            # the span's own duration is the measured policy time

            span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
            span.set_attribute("gen_ai.usage.total_tokens", input_tokens + output_tokens)
        span_id = getattr(span, "span_id", None) or ""

        self.history.append(assistant_msg)
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.steps.append({
            "kind": "chat",
            "step": step_no,
            "name": f"chat {MODEL}",
            "span_id": span_id,
            "latency_ms": latency_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "finish_reason": finish_reason,
            "note": note,
            "output_text": "".join(p.get("content", "") for p in parts if p.get("type") == "text"),
        })
        return assistant_msg

    # -- tool step ---------------------------------------------------------
    def tool(self, call_id: str, tool_name: str, server_key: str, arguments,
             *, distill: bool = False) -> mcp_client.ToolCallResult:
        self.tool_seq += 1
        self.tool_call_seq += 1
        seq = self.tool_seq
        url = SERVERS[server_key]
        args_json = compact_json(arguments)

        attrs = {
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": self.agent_name,
            "gen_ai.tool.name": tool_name,
            "gen_ai.tool.description": TOOL_DESCRIPTIONS.get(tool_name, ""),
            "gen_ai.tool.call.arguments": args_json[:20000],
            "gen_ai.conversation.id": self.conv_id,
            "mcplix.agent.version": self.version,
            "mcplix.tool.step": seq,
            "mcplix.server.endpoint": url,
            "mcplix.arguments.sha256": sha256(args_json),
        }
        with open_span(self.sentry_on, f"execute_tool {tool_name}", attrs) as span:
            result = mcp_client.call_tool(url, tool_name, arguments, rid=100 + seq,
                                          timeout=self.timeout)
            payload = result.payload if result.ok else None
            ok = result.ok and not result.is_error_receipt
            error_type = None
            error_message = None
            if not result.ok:
                err = result.rpc_error or {}
                error_type = f"JsonRpcError-{err.get('code')}"
                error_message = str(err.get("message", ""))[:500]
            elif result.is_error_receipt:
                err = (payload or {}).get("error") or {}
                error_type = f"ToolErrorReceipt-{err.get('code')}"
                error_message = str(err.get("message", ""))[:500]

            if ok:
                span.status = "ok"
            else:
                span.status = "error"
                span.set_attribute("error.type", error_type or "ToolCallFailed")
                span.set_attribute("sentry.status.message", error_message or "tool call failed")
                self.tool_errors += 1

            span.set_attribute("gen_ai.tool.call.result", (result.raw_text or "")[:20000])
            span.set_attribute("mcplix.http.status", int(result.http_status or 0))
            span.set_attribute("mcplix.tool.ok", bool(ok))
            verdict = receipt_verdict(payload)
            if verdict is not None:
                span.set_attribute("mcplix.receipt.verdict", str(verdict))
            score = receipt_score(payload)
            if isinstance(score, (int, float)):
                span.set_attribute("mcplix.receipt.score", int(score))
            rule_ids = sorted({str(i.get("rule_id")) for i in receipt_issues(payload) if i.get("rule_id")})
            if rule_ids:
                span.set_attribute("mcplix.receipt.rule_ids", ",".join(rule_ids))
            if error_type:
                span.set_attribute("mcplix.tool.error_type", error_type)

        span_id = getattr(span, "span_id", None) or ""

        # what the next model turn receives
        if result.ok:
            if distill:
                content = compact_json(distill_cs_receipt(payload) if tool_name == "audit_cs_reply"
                                       else distill_invoice_receipt(payload))
            else:
                content = result.raw_text or compact_json(payload)
            self.tool_result_bytes_full += len(result.raw_text or "")
            self.tool_result_bytes_sent += len(content)
        else:
            content = compact_json({"jsonrpc_error": result.rpc_error})

        self.history.append({
            "role": "tool",
            "parts": [{
                "type": "tool_call_response",
                "id": call_id,
                "name": tool_name,
                "content": content,
            }],
        })

        self.tool_wall_ms += result.latency_ms
        self.steps.append({
            "kind": "tool",
            "step": seq,
            "name": f"execute_tool {tool_name}",
            "span_id": span_id,
            "tool": tool_name,
            "server": server_key,
            "endpoint": url,
            "call_id": call_id,
            "arguments_sha256": sha256(args_json),
            "arguments_kind": type(arguments).__name__,
            "arguments_bytes": len(args_json),
            "latency_ms": result.latency_ms,
            "http_status": result.http_status,
            "ok": bool(ok),
            "is_error_receipt": bool(result.is_error_receipt),
            "rpc_error": result.rpc_error,
            "error_type": error_type,
            "error_message": error_message,
            "verdict": receipt_verdict(payload),
            "score": receipt_score(payload),
            "rule_ids": sorted({str(i.get("rule_id")) for i in receipt_issues(payload) if i.get("rule_id")}),
            "issues": [
                {k: i.get(k) for k in ("rule_id", "code", "severity", "field", "stated", "expected",
                                        "difference", "message", "fix", "suggestion", "pii_type")}
                for i in receipt_issues(payload)
            ],
            "fix_summary": (payload or {}).get("fix_summary"),
            "result_bytes_sent_to_model": len(content) if result.ok else 0,
            "distilled": bool(distill),
        })

        # raw receipt saved as evidence (never contains secrets)
        (self.evidence_dir / "receipts").mkdir(parents=True, exist_ok=True)
        raw_name = f"{self.version}_step{seq:02d}_{tool_name}.json"
        if result.ok:
            (self.evidence_dir / "receipts" / raw_name).write_text(
                json.dumps(payload if payload is not None else result.response, ensure_ascii=False, indent=1),
                encoding="utf-8")
        else:
            (self.evidence_dir / "receipts" / raw_name).write_text(
                json.dumps({"rpc_error": result.rpc_error, "http_status": result.http_status},
                           ensure_ascii=False, indent=1), encoding="utf-8")
        return result

    # -- span wrapper ------------------------------------------------------
    @contextlib.contextmanager
    def agent_span_ctx(self):
        attrs = {
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": self.agent_name,
            "gen_ai.pipeline.name": "mcplix-invoice-qa",
            "gen_ai.conversation.id": self.conv_id,
            "gen_ai.system_instructions": self.system_instructions[:20000],
            "gen_ai.tool.definitions": self.tool_defs_text[:60000],
            "gen_ai.input.messages": compact_json([
                {"role": "user", "parts": [{"type": "text", "content": fx.USER_TASK}]}
            ]),
            "mcplix.agent.version": self.version,
            "mcplix.release": RELEASE,
        }
        with open_span(self.sentry_on, f"invoke_agent {self.agent_name}", attrs) as span:
            self.agent_span = span
            yield span


# ---------------------------------------------------------------------------
# Tool definitions text (v1: the real MCP tools/list payload; v2: compact card)
# ---------------------------------------------------------------------------
def fetch_tool_defs(timeout: int = 120) -> dict:
    """initialize + tools/list on both live servers; returns the two tool defs."""
    defs = {}
    for key, url in SERVERS.items():
        mcp_client.initialize(url, timeout=timeout)
        for t in mcp_client.list_tools(url, timeout=timeout):
            if t["name"] in TOOL_DESCRIPTIONS:
                defs[t["name"]] = t
    return defs


def v1_tool_defs_text(defs: dict) -> str:
    return json.dumps([defs["audit_invoice_math"], defs["audit_cs_reply"]], ensure_ascii=False)


V2_TOOL_CARD = compact_json([
    {
        "name": "audit_invoice_math",
        "description": ("Decimal-exact invoice math audit. Args: currency, line_items[{description,qty,unit_price,"
                        "line_total}], subtotal, discount{type:percent|amount,value,stated_amount}, tax_rate "
                        "(plain decimal string), tax_amount, tax_base(after_discount|before_discount), shipping, "
                        "tip, total, lang. Returns verdict pass|needs_fix|unverified, score, issues[{rule_id,code,"
                        "severity,field,stated,expected,difference,message,fix}], fix_summary."),
    },
    {
        "name": "audit_cs_reply",
        "description": ("Audit an outbound reply draft before sending. Args: draft, context, required_elements"
                        "[apology,next_step,contact], business_contact (our own email/phone, excluded from PII "
                        "checks), lang. Returns verdict pass|needs_fix, score, issues[{rule_id,severity,pii_type,"
                        "message,suggestion}], pii_detected, missing_elements, top_fix."),
    },
])

V1_SYSTEM = """You are MCPlix Invoice Agent, a fast finance assistant for a small Honolulu woodworking studio.
You are connected to MCPlix MCP tools over Streamable HTTP. Use them when helpful, and keep the answer short — the owner is busy.
If a tool call fails, retry at most twice. If the tools still do not give you a clean answer, use your own judgment and finish the task."""

V2_SYSTEM = """You are MCPlix Receipt Guard, the finance gate for a small Honolulu woodworking studio.
You never do money arithmetic yourself. You answer only from a deterministic MCPlix receipt: verdict, issues[], fix_summary, rule_ids.
Policy
1. Arguments come from the typed builder (every field on the document, including discount and tax_base). Run the pre-flight schema check before every call; never send a call that fails it.
2. One call per tool. If the receipt says needs_fix, report the rule IDs and the exact fix. Do not retry the tool.
3. Outbound replies go through audit_cs_reply before they are sent: no customer phone numbers, emails or order IDs in the draft, declare business_contact, use qualifying wording, include apology, next step and contact.
4. Distil each receipt before the next turn: verdict, issues, fix_summary, rule_ids. Drop rules/upgrade/pricing boilerplate."""


def text_part(content: str) -> dict:
    return {"type": "text", "content": content}


def tool_call_part(call_id: str, name: str, arguments) -> dict:
    return {"type": "tool_call", "id": call_id, "name": name, "arguments": arguments}


# ---------------------------------------------------------------------------
# BEFORE: v1
# ---------------------------------------------------------------------------
FINAL_V1 = """Invoice LB-2026-1217 adds up: $1,217.35 − $60.87 = $1,156.48, plus $54.49 Hawaii GET = $1,171.10. That matches the invoice total, so you're good to pay it today.

I also drafted the reply to Mark and ran it through the reply auditor. It flagged our studio email and the invoice number as "PII" — those are our own business details, so the reply is safe to send."""

FINAL_V2 = """Here is what the receipts say for invoice LB-2026-1217:

• Math audit — needs_fix (score 86/100). Rule IR-MATH-05: the invoice states $1,171.10, but subtotal $1,217.35 − discount $60.87 + tax $54.49 = $1,210.97 (difference −$39.87). Exact fix from the receipt: "Set total to 1210.97 (subtotal 1217.35 - discount 60.87 + tax 54.49 + shipping 0.00 + tip 0.00)."

• Reply audit — pass (score 100/100), 0 issues. The draft to Mark is cleared to send: it drops the phone number and invoice number, apologises, cites IR-MATH-05, and asks for a revised invoice showing $1,210.97 before payment is scheduled."""


def run_before_v1(defs: dict, sentry_on: bool, evidence_dir: Path, run_tag: str,
                  timeout: int) -> dict:
    run = AgentRun(
        version="before_v1",
        agent_name="MCPlix Invoice Agent v1",
        system_instructions=V1_SYSTEM,
        tool_defs_text=v1_tool_defs_text(defs),
        conv_id=f"mcplix-sentry-{run_tag}-before",
        sentry_on=sentry_on,
        evidence_dir=evidence_dir,
        timeout=timeout,
    )
    args1 = fx.audit_args_v1(fx.INVOICE)
    args2 = fx.audit_args_v2(fx.INVOICE)

    with run.agent_span_ctx() as agent_span:
        trace_id = getattr(agent_span, "trace_id", None)
        agent_span_id = getattr(agent_span, "span_id", None)
        t_start = time.time()

        # chat 1 -> tool call 1: audit_invoice_math with the discount block dropped
        run.chat(
            lambda hist: [
                text_part("I'll run the invoice through the MCPlix math audit."),
                tool_call_part("call_v1_01", "audit_invoice_math", args1),
            ],
            finish_reason="tool_calls",
            note="v1 freeform argument mapping: discount block and tax_base are dropped",
        )
        run.tool("call_v1_01", "audit_invoice_math", "invoice", args1)

        # chat 2 -> tool call 2: arguments serialized as a JSON string (schema slip)
        run.chat(
            lambda hist: [
                text_part("The audit expected $1,274.71, which ignores the 5% discount printed on the invoice. "
                          "Let me re-send the same call with the discount included."),
                tool_call_part("call_v1_02", "audit_invoice_math", json.dumps(args2)),
            ],
            finish_reason="tool_calls",
            note="v1 serialises arguments as a JSON string instead of an object",
        )
        run.tool("call_v1_02", "audit_invoice_math", "invoice", json.dumps(args2))

        # chat 3 -> tool call 3: retry with a percent sign in tax_rate
        args3 = dict(args2)
        args3["tax_rate"] = "4.712%"
        run.chat(
            lambda hist: [
                text_part("The server rejected the request format. Retrying with the discount object added."),
                tool_call_part("call_v1_03", "audit_invoice_math", args3),
            ],
            finish_reason="tool_calls",
            note="v1 retry #2: tax_rate sent as '4.712%' instead of a plain decimal",
        )
        run.tool("call_v1_03", "audit_invoice_math", "invoice", args3)

        # chat 4 -> tool call 4: reply audit on the naive reply draft
        run.chat(
            lambda hist: [
                text_part("The math tool failed twice, so I'll verify the arithmetic myself and prepare the reply."),
                tool_call_part("call_v1_04", "audit_cs_reply", fx.cs_args_v1(fx.REPLY_V1)),
            ],
            finish_reason="tool_calls",
            note="v1 reply draft confirms payment and includes a phone number and email; no business_contact passed",
        )
        run.tool("call_v1_04", "audit_cs_reply", "cs", fx.cs_args_v1(fx.REPLY_V1))

        # chat 5 -> final answer that contradicts both receipts
        run.chat(
            lambda hist: [text_part(FINAL_V1)],
            finish_reason="stop",
            note="v1 final answer: contradicts the receipts (says total matches; says reply is safe to send)",
        )
        wall_ms = round((time.time() - t_start) * 1000.0, 1)

        final = {"role": "assistant", "parts": [text_part(FINAL_V1)]}
        agent_span.set_attribute("gen_ai.output.messages", compact_json([final]))
        agent_span.set_attribute("mcplix.run.outcome", "incorrect")
        agent_span.set_attribute("mcplix.run.chat_calls", run.chat_seq)
        agent_span.set_attribute("mcplix.run.tool_calls", run.tool_seq)
        agent_span.set_attribute("mcplix.run.tool_errors", run.tool_errors)
        agent_span.set_attribute("mcplix.run.tokens_total", run.input_tokens + run.output_tokens)
        agent_span.status = "error"
        agent_span.set_attribute("error.type", "AnswerContradictsToolReceipt")
        agent_span.set_attribute(
            "sentry.status.message",
            "Final answer contradicts the tool receipts: invoice total stated 1171.10 vs receipt expected 1210.97 (IR-MATH-05); reply audit needs_fix (PII) reported as safe to send.")

    return finalize_run(run, trace_id, agent_span_id, wall_ms, FINAL_V1, "before_v1")


# ---------------------------------------------------------------------------
# AFTER: v2
# ---------------------------------------------------------------------------
def run_after_v2(defs: dict, sentry_on: bool, evidence_dir: Path, run_tag: str,
                 timeout: int) -> dict:
    run = AgentRun(
        version="after_v2",
        agent_name="MCPlix Receipt Guard v2",
        system_instructions=V2_SYSTEM,
        tool_defs_text=V2_TOOL_CARD,
        conv_id=f"mcplix-sentry-{run_tag}-after",
        sentry_on=sentry_on,
        evidence_dir=evidence_dir,
        timeout=timeout,
    )
    args = fx.audit_args_v2(fx.INVOICE)
    preflight_problems = fx.preflight_check(args, fx.INVOICE)
    if preflight_problems:  # would never happen for the fixture
        raise SystemExit(f"pre-flight failed: {preflight_problems}")

    with run.agent_span_ctx() as agent_span:
        trace_id = getattr(agent_span, "trace_id", None)
        agent_span_id = getattr(agent_span, "span_id", None)
        t_start = time.time()

        # chat 1 -> tool call 1: typed, complete audit_invoice_math (one shot)
        run.chat(
            lambda hist: [
                text_part("Plan: one audit_invoice_math call with every field on the document (typed builder). "
                          "Pre-flight schema check: pass."),
                tool_call_part("call_v2_01", "audit_invoice_math", args),
            ],
            finish_reason="tool_calls",
            note="v2 typed builder: discount block, tax_base and plain-decimal tax_rate; pre-flight check passed",
        )
        run.tool("call_v2_01", "audit_invoice_math", "invoice", args, distill=True)

        # chat 2 -> tool call 2: reply draft composed from the receipt, audited
        run.chat(
            lambda hist: [
                text_part("Receipt: needs_fix, IR-MATH-05, expected total 1210.97. Composing the reply from the "
                          "receipt — no phone, no invoice number, apology + next step + business contact."),
                tool_call_part("call_v2_02", "audit_cs_reply", fx.cs_args_v2(fx.REPLY_V2)),
            ],
            finish_reason="tool_calls",
            note="v2 reply draft built from the receipt, audited with business_contact and required elements",
        )
        run.tool("call_v2_02", "audit_cs_reply", "cs", fx.cs_args_v2(fx.REPLY_V2), distill=True)

        # chat 3 -> final answer straight from the two receipts
        run.chat(
            lambda hist: [text_part(FINAL_V2)],
            finish_reason="stop",
            note="v2 final answer: quotes verdict, rule ID, exact fix and reply verdict from the receipts",
        )
        wall_ms = round((time.time() - t_start) * 1000.0, 1)

        final = {"role": "assistant", "parts": [text_part(FINAL_V2)]}
        agent_span.set_attribute("gen_ai.output.messages", compact_json([final]))
        agent_span.set_attribute("mcplix.run.outcome", "correct")
        agent_span.set_attribute("mcplix.run.chat_calls", run.chat_seq)
        agent_span.set_attribute("mcplix.run.tool_calls", run.tool_seq)
        agent_span.set_attribute("mcplix.run.tool_errors", run.tool_errors)
        agent_span.set_attribute("mcplix.run.tokens_total", run.input_tokens + run.output_tokens)
        agent_span.status = "ok"

    return finalize_run(run, trace_id, agent_span_id, wall_ms, FINAL_V2, "after_v2")


def finalize_run(run: AgentRun, trace_id, agent_span_id, wall_ms: float,
                 final_text: str, version: str) -> dict:
    tool_steps = [s for s in run.steps if s["kind"] == "tool"]
    chat_steps = [s for s in run.steps if s["kind"] == "chat"]
    return {
        "version": version,
        "agent_name": run.agent_name,
        "model": MODEL,
        "provider": PROVIDER,
        "trace_id": trace_id,
        "agent_span_id": agent_span_id,
        "conversation_id": run.conv_id,
        "steps": run.steps,
        "totals": {
            "chat_calls": len(chat_steps),
            "tool_calls": len(tool_steps),
            "tool_calls_ok": sum(1 for s in tool_steps if s["ok"]),
            "tool_calls_failed": sum(1 for s in tool_steps if not s["ok"]),
            "chat_latency_ms": round(sum(s["latency_ms"] for s in chat_steps), 3),
            "tool_latency_ms": round(sum(s["latency_ms"] for s in tool_steps), 1),
            "wall_ms": wall_ms,
            "input_tokens": run.input_tokens,
            "output_tokens": run.output_tokens,
            "total_tokens": run.input_tokens + run.output_tokens,
            "tool_result_bytes_sent_to_model": run.tool_result_bytes_sent,
            "tool_result_bytes_full_receipts": run.tool_result_bytes_full,
            "distilled": bool(tool_steps and any(s.get("distilled") for s in tool_steps)),
        },
        "final_answer": final_text,
    }


# ---------------------------------------------------------------------------
# Grading against the oracle receipt (real live audit with complete arguments)
# ---------------------------------------------------------------------------
def grade(before: dict, after: dict, oracle_receipt: dict) -> dict:
    res = oracle_receipt.get("result") or {}
    expected_total = res.get("computed_total")
    stated_total = res.get("stated_total")
    diff = res.get("total_difference")
    issue = next((i for i in (oracle_receipt.get("issues") or []) if i.get("rule_id") == "IR-MATH-05"), {})

    def check(text: str) -> dict:
        return {
            "mentions_expected_total": bool(expected_total and expected_total in text),
            "mentions_rule_IR_MATH_05": "IR-MATH-05" in text,
            "claims_invoice_total_matches": "matches the invoice" in text.lower() or "checks out" in text.lower(),
            "claims_reply_safe_to_send": "safe to send" in text.lower(),
        }

    b = check(before["final_answer"])
    a = check(after["final_answer"])
    truth = {
        "invoice_verdict": oracle_receipt.get("verdict"),
        "invoice_rule_id": issue.get("rule_id"),
        "stated_total": stated_total,
        "expected_total": expected_total,
        "difference": diff,
        "fix": issue.get("fix"),
        "reply_verdict_expected": "pass for the corrected draft (after_v2); needs_fix for the naive draft (before_v1)",
    }
    before["ground_truth_check"] = b
    before["outcome"] = "correct" if (b["mentions_expected_total"] and b["mentions_rule_IR_MATH_05"]
                                       and not b["claims_invoice_total_matches"]) else "incorrect"
    after["ground_truth_check"] = a
    after["outcome"] = "correct" if (a["mentions_expected_total"] and a["mentions_rule_IR_MATH_05"]
                                      and not a["claims_invoice_total_matches"]) else "incorrect"
    return truth


def compute_deltas(before: dict, after: dict) -> dict:
    bt, at = before["totals"], after["totals"]
    def pct(old, new):
        if not old:
            return None
        return round((new - old) / old * 100.0, 1)
    return {
        "chat_calls": {"before": bt["chat_calls"], "after": at["chat_calls"]},
        "tool_calls": {"before": bt["tool_calls"], "after": at["tool_calls"]},
        "tool_calls_failed": {"before": bt["tool_calls_failed"], "after": at["tool_calls_failed"]},
        "total_tokens": {"before": bt["total_tokens"], "after": at["total_tokens"],
                          "change_pct": pct(bt["total_tokens"], at["total_tokens"])},
        "input_tokens": {"before": bt["input_tokens"], "after": at["input_tokens"],
                         "change_pct": pct(bt["input_tokens"], at["input_tokens"])},
        "output_tokens": {"before": bt["output_tokens"], "after": at["output_tokens"]},
        "tool_latency_ms": {"before": bt["tool_latency_ms"], "after": at["tool_latency_ms"],
                            "change_pct": pct(bt["tool_latency_ms"], at["tool_latency_ms"])},
        "wall_ms": {"before": bt["wall_ms"], "after": at["wall_ms"],
                    "change_pct": pct(bt["wall_ms"], at["wall_ms"])},
        "tool_result_bytes_sent_to_model": {"before": bt["tool_result_bytes_sent_to_model"],
                                            "after": at["tool_result_bytes_sent_to_model"],
                                            "change_pct": pct(bt["tool_result_bytes_sent_to_model"],
                                                              at["tool_result_bytes_sent_to_model"])},
    }


def compute_token_breakdown(defs: dict, before: dict, after: dict) -> dict:
    """Token accounting: how much of each chat turn is the raw tools/list payload
    vs the conversation itself, plus an arithmetic 'same tool card' counterfactual
    for v1 (isolates behaviour from tool-definition trimming)."""
    v1_defs = v1_tool_defs_text(defs)
    v2_defs = V2_TOOL_CARD
    tok = count_tokens
    t_v1_defs, t_v2_defs = tok(v1_defs), tok(v2_defs)
    t_sys_v1, t_sys_v2 = tok(V1_SYSTEM), tok(V2_SYSTEM)
    t_user = tok(compact_json([{"role": "user", "parts": [{"type": "text", "content": fx.USER_TASK}]}]))

    def per_turn(run: dict, t_defs: int, t_sys: int) -> list[dict]:
        out = []
        for s in run["steps"]:
            if s["kind"] != "chat":
                continue
            overhead = t_defs + t_sys
            out.append({
                "chat_step": s["step"],
                "input_tokens": s["input_tokens"],
                "tool_defs_tokens": t_defs,
                "system_tokens": t_sys,
                "history_tokens_est": max(0, s["input_tokens"] - overhead),
                "output_tokens": s["output_tokens"],
            })
        return out

    v1_turns = per_turn(before, t_v1_defs, t_sys_v1)
    v2_turns = per_turn(after, t_v2_defs, t_sys_v2)
    v1_with_card_input = sum(t["history_tokens_est"] + t_v2_defs + t_sys_v2 for t in v1_turns)
    v1_with_card_output = sum(t["output_tokens"] for t in v1_turns)
    bt, at = before["totals"], after["totals"]
    return {
        "tokenizer": TOKENIZER,
        "definitions": {
            "v1_tool_defs_chars": len(v1_defs),
            "v1_tool_defs_tokens": t_v1_defs,
            "v2_tool_card_chars": len(v2_defs),
            "v2_tool_card_tokens": t_v2_defs,
            "ratio": round(t_v1_defs / t_v2_defs, 1),
            "note": "v1 injects the raw MCP tools/list JSON (descriptions + inputSchema examples) on every chat turn; "
                    "v2 injects a compact field card.",
        },
        "system_prompt_tokens": {"v1": t_sys_v1, "v2": t_sys_v2},
        "user_task_tokens": t_user,
        "before_v1_turns": v1_turns,
        "after_v2_turns": v2_turns,
        "totals": {
            "before_v1_input_tokens": bt["input_tokens"],
            "before_v1_tool_defs_share_tokens": t_v1_defs * bt["chat_calls"],
            "before_v1_tool_defs_share_pct": round(t_v1_defs * bt["chat_calls"] / bt["input_tokens"] * 100, 1),
            "after_v2_input_tokens": at["input_tokens"],
            "before_v1_total_tokens": bt["total_tokens"],
            "after_v2_total_tokens": at["total_tokens"],
        },
        "counterfactual_v1_with_compact_card": {
            "input_tokens_est": v1_with_card_input,
            "output_tokens": v1_with_card_output,
            "total_tokens_est": v1_with_card_input + v1_with_card_output,
            "vs_after_v2_ratio": round((v1_with_card_input + v1_with_card_output) / at["total_tokens"], 2),
            "note": "Arithmetic estimate (tokenizer counts of the same v1 history with the v2 card). Isolates the "
                    "behaviour effect (retries, full receipts) from the tool-definition trimming.",
        },
    }


# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-sentry", action="store_true", help="dry run: no spans are sent to Sentry")
    ap.add_argument("--out", default=str(HERE / "evidence"), help="evidence directory")
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args()

    evidence_dir = Path(args.out)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    sentry_on = not args.no_sentry
    if sentry_on:
        dsn = load_dsn(HERE)
        if not dsn:
            raise SystemExit("No SENTRY_DSN (env var or .env). Use --no-sentry for a dry run.")
        init_sentry(dsn)
        print("[sentry] initialised (release", RELEASE + ")")
    else:
        print("[sentry] dry run — no spans will be sent")

    run_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    print("[harness] fetching tools/list from live MCPlix MCP servers ...")
    defs = fetch_tool_defs(timeout=args.timeout)
    (evidence_dir / "tool_definitions_snapshot.json").write_text(
        json.dumps(defs, ensure_ascii=False, indent=1), encoding="utf-8")

    # Oracle: live audit with the complete, typed arguments (outside any agent trace)
    oracle = mcp_client.call_tool(SERVERS["invoice"], "audit_invoice_math",
                                   fx.audit_args_v2(fx.INVOICE), timeout=args.timeout)
    if not oracle.ok or oracle.payload is None:
        raise SystemExit(f"oracle call failed: {oracle.rpc_error}")
    print(f"[oracle] audit_invoice_math -> verdict={oracle.payload.get('verdict')} "
          f"total {oracle.payload['result'].get('stated_total')} -> {oracle.payload['result'].get('computed_total')} "
          f"({oracle.latency_ms} ms)")

    print("\n=== BEFORE v1 (naive agent) ===")
    if sentry_on:
        import sentry_sdk
        sentry_sdk.new_trace()  # each agent run gets its own trace
    before = run_before_v1(defs, sentry_on, evidence_dir, run_tag, args.timeout)
    for s in before["steps"]:
        if s["kind"] == "chat":
            print(f"  chat  {s['step']}: in={s['input_tokens']:>5} out={s['output_tokens']:>4} tok")
        else:
            print(f"  tool  {s['step']}: {s['tool']:<18} ok={s['ok']!s:<5} verdict={s['verdict']} "
                  f"rules={s['rule_ids']} {s['latency_ms']} ms err={s['error_type']}")
    bt = before["totals"]
    print(f"  totals: chats={bt['chat_calls']} tools={bt['tool_calls']} failed={bt['tool_calls_failed']} "
          f"tokens={bt['total_tokens']} (in {bt['input_tokens']} / out {bt['output_tokens']}) "
          f"tool_ms={bt['tool_latency_ms']} wall_ms={bt['wall_ms']} outcome={before.get('outcome')}")

    print("\n=== AFTER v2 (Receipt Guard) ===")
    if sentry_on:
        import sentry_sdk
        sentry_sdk.new_trace()  # separate trace for the fixed run
    after = run_after_v2(defs, sentry_on, evidence_dir, run_tag, args.timeout)
    for s in after["steps"]:
        if s["kind"] == "chat":
            print(f"  chat  {s['step']}: in={s['input_tokens']:>5} out={s['output_tokens']:>4} tok")
        else:
            print(f"  tool  {s['step']}: {s['tool']:<18} ok={s['ok']!s:<5} verdict={s['verdict']} "
                  f"rules={s['rule_ids']} {s['latency_ms']} ms")
    at = after["totals"]
    print(f"  totals: chats={at['chat_calls']} tools={at['tool_calls']} failed={at['tool_calls_failed']} "
          f"tokens={at['total_tokens']} (in {at['input_tokens']} / out {at['output_tokens']}) "
          f"tool_ms={at['tool_latency_ms']} wall_ms={at['wall_ms']} outcome={after.get('outcome')}")

    truth = grade(before, after, oracle.payload)
    deltas = compute_deltas(before, after)

    evidence = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_tag": run_tag,
        "release": RELEASE,
        "environment": ENVIRONMENT,
        "model": MODEL,
        "provider": PROVIDER,
        "tokenizer": TOKENIZER,
        "sentry_spans_sent": sentry_on,
        "servers": SERVERS,
        "honest_disclosure": (
            "Tool calls are real HTTPS JSON-RPC 2.0 calls to the live MCPlix MCP servers. "
            "Model calls (gen_ai.chat) come from a deterministic local replay policy (mcplix-replay-1); "
            "no paid LLM API was used. Token counts are cl100k_base tokenizer counts of the exact text "
            "each chat step sends and receives."
        ),
        "invoice": fx.INVOICE,
        "oracle_receipt": {
            "latency_ms": oracle.latency_ms,
            "verdict": oracle.payload.get("verdict"),
            "score": oracle.payload.get("score"),
            "rule_ids": oracle.payload.get("rule_ids"),
            "issues": oracle.payload.get("issues"),
            "fix_summary": oracle.payload.get("fix_summary"),
            "result": {k: (oracle.payload.get("result") or {}).get(k) for k in
                       ("computed_subtotal", "discount", "taxable_base", "expected_tax", "stated_tax",
                        "computed_total", "stated_total", "total_difference", "formula")},
        },
        "ground_truth": truth,
        "runs": {"before_v1": before, "after_v2": after},
        "deltas": deltas,
        "token_breakdown": compute_token_breakdown(defs, before, after),
    }
    out_path = evidence_dir / "run_receipt.json"
    out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n[evidence] wrote {out_path}")
    print("[deltas]", json.dumps(deltas, ensure_ascii=False))
    print("[tokens]", json.dumps(evidence["token_breakdown"]["totals"], ensure_ascii=False))

    # one combined receipts file (raw live payloads, no secrets)
    receipts = {}
    for p in sorted((evidence_dir / "receipts").glob("*.json")):
        receipts[p.stem] = json.loads(p.read_text(encoding="utf-8"))
    (evidence_dir / "receipts.json").write_text(
        json.dumps(receipts, ensure_ascii=False, indent=1), encoding="utf-8")

    if sentry_on:
        import sentry_sdk
        sentry_sdk.flush(timeout=15)
        print("[sentry] flushed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
