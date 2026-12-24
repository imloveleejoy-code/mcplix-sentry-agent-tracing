# The receipt was right. The agent was confident. Sentry caught it.

**MCPlix × Sentry Agent Tracing — a Before/After experiment.** One vendor invoice, one outbound reply, two agent profiles, sixteen spans, and a deterministic MCP receipt behind each of them.

> **Live demo:** https://imloveleejoy-code.github.io/mcplix-sentry-agent-tracing/
> **Challenge:** [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02) (`#sentrychallenge`)
> **Spend:** $0 (Sentry free Developer plan · no paid LLM API · no credit card)

---

## What happened (the short version)

A Honolulu woodworking studio gets a vendor invoice (`LB-2026-1217`, $1,217.35 subtotal, 5 % discount, Hawaii GET 4.712 %). The stated total is **$1,171.10**, but its own line items add up to **$1,210.97** — a **$39.87** shortfall.

We ran the same invoice through two versions of the same agent, instrumented with Sentry's Agent Tracing span conventions (`gen_ai.invoke_agent` → `gen_ai.chat` + `gen_ai.execute_tool`).

| | Before · v1 `MCPlix Invoice Agent` | After · v2 `MCPlix Receipt Guard` | |
| --- | ---: | ---: | ---: |
| Chat turns (LLM calls) | 5 | 3 | −2 |
| Tool calls | 4 | 2 | −2 |
| Failed tool calls | 2 | 0 | −2 |
| Total tokens | 59,742 | 4,131 | **−93.1 %** |
| Input tokens | 58,743 | 3,392 | −94.2 % |
| Tool wall time | 332.8 ms | 156.5 ms | −53.0 % |
| Trace wall time | 367.1 ms | 160.8 ms | −56.2 % |
| Receipt bytes fed back to the model | 9,308 | 833 | −91.1 % |
| Outcome (graded against the live receipt) | **incorrect** | **correct** | |

### What went wrong in v1 — three broken calls and one confident lie

1. **Freeform arguments dropped the discount.** v1 sent `audit_invoice_math` without the `discount` block, so the live tool answered against the wrong tax base: `IR-MATH-04` (tax 54.49 vs 57.36) and `IR-MATH-05` (total 1,171.10 vs 1,274.71).
2. **Arguments serialized as a JSON string.** The server rejected the call: `JsonRpcError -32602 · Invalid params: 'arguments' must be an object` — a broken tool call in the trace.
3. **A percent sign in a number.** Retry #2 sent `tax_rate: "4.712%"` → deterministic error receipt `invalid_decimal` (`ToolErrorReceipt-invalid_decimal`) — broken tool call #2. The retry budget was now exhausted.
4. **It fell back to mental math and lied.** v1's final answer: *"…$1,217.35 − $60.87 = $1,156.48, plus $54.49 Hawaii GET = $1,171.10. That matches the invoice total, so you're good to pay it today."* It also ran its reply draft through `audit_cs_reply`, got `needs_fix` (score 0: `CR-REPLY-01` PII × 3 — phone, email, order id; `CR-REPLY-05` missing apology) and called the draft **"safe to send"**.

Sentry marks the agent span `error` with `error.type = AnswerContradictsToolReceipt` (the harness grades the final answer against the live oracle receipt) and the two failed tool spans as errors — **Errors 3** on the dashboard.

### How v2 fixed it

| Fix | In the trace |
| --- | --- |
| Typed argument builder — every field on the document (line items, discount, tax base, plain-decimal rate) | `execute_tool audit_invoice_math` → `needs_fix`, single rule `IR-MATH-05`, expected 1,210.97, fix `Set total to 1210.97 (…)` |
| Pre-flight schema check before every HTTP call | 0 broken tool calls; `arguments` always an object, `tax_rate` never carries `%` |
| One call per tool; no blind retries; answer only from the receipt | 3 chat turns instead of 5; final answer quotes the rule ID, the numbers and the fix verbatim |
| Reply draft built from the receipt (no phone, no invoice number; apology + next step + business contact declared) | `execute_tool audit_cs_reply` → `pass` (score 100) |
| Receipt distillation + compact tool card before the next model turn | receipt bytes 9,308 → 833; tool definitions 8,945 → 190 tokens per turn |

Even with **the same compact tool card on both runs** the naive conversation would still cost ~16,512 tokens — **4.0× v2** — so the win is not just prompt trimming: it is the retries, the full receipts and the extra turns. (Arithmetic counterfactual in `evidence/run_receipt.json → token_breakdown`.)

---

## Honest disclosure — what is real and what is not

* **Tool calls are real.** Every `execute_tool` span is a real HTTPS JSON-RPC 2.0 `tools/call` to the live MCPlix MCP servers over Streamable HTTP:
  * `https://invoice-receipt-qa-mcp.onrender.com/mcp` → `audit_invoice_math`
  * `https://cs-review-qa-mcp.onrender.com/mcp` → `audit_cs_reply`
  Latencies, HTTP status, receipts, verdicts, scores, rule IDs and errors are measured, not mocked.
* **Model calls are a deterministic local replay policy.** No paid LLM API was called, to keep the challenge at $0. Each `gen_ai.chat` span is produced by `mcplix-replay-1` (a scripted policy in `agent_demo.py`), and its `gen_ai.usage.*_tokens` are **cl100k_base tokenizer counts** (tiktoken) of the exact text that turn sends and receives: system instructions + tool definitions + full message history (input) and the assistant message (output).
* **Sub-millisecond chat spans are honest.** The replay policy is local and instantaneous, so the trace wall clock is dominated by the real network round trips to the MCP servers. With a hosted LLM each extra chat turn would add seconds on top.
* **Tool output echoed back to the model is capped at 4,000 characters** (`mcp_client.ECHO_LIMIT`). The two large “before” receipts are ~6.2 kB and ~5.5 kB, so v1's token count (59,742) is a conservative floor — with the full receipts it would be a few thousand tokens higher. The cap does not touch the after run (its distilled receipt is 626 bytes).
* **No DSN or secret is committed.** The Sentry DSN is read from `SENTRY_DSN` or an untracked `.env`.
* **No fake users, no fake revenue.** This is a local experiment on a fixture invoice; the studio, vendor and invoice are realistic test data.

---

## What Sentry saw

| AI Agents → Overview | Before · Agent Activity (3 errors) |
| --- | --- |
| ![AI Agents dashboard](docs/screenshots/sentry-ai-agents-dashboard.png) | ![Before agent activity](docs/screenshots/sentry-before-agent-activity.png) |
| **Broken tool call (JsonRpcError −32602)** | **After · Agent Activity (0 errors)** |
| ![Broken tool call span](docs/screenshots/sentry-span-before-broken-tool-call.png) | ![After agent activity](docs/screenshots/sentry-after-agent-activity.png) |

The project is `mcplix / mcplix-agent-qa` (Sentry org `mcplix`, US region). The two traces:
`fdd21447ee104a61b8fb1775bd8791b6` (before_v1) and `c251ed88227143f581885625b65a9749` (after_v2).

### Spans emitted

```
invoke_agent MCPlix Invoice Agent v1      gen_ai.invoke_agent     367.15 ms   status error (AnswerContradictsToolReceipt)
├─ chat mcplix-replay-1                   gen_ai.chat                0.04 ms   9,326 in / 200 out
├─ execute_tool audit_invoice_math        gen_ai.execute_tool       85.58 ms   needs_fix  IR-MATH-04 · IR-MATH-05  (discount dropped)
├─ chat mcplix-replay-1                   gen_ai.chat                0.03 ms   11,314 in / 309 out
├─ execute_tool audit_invoice_math        gen_ai.execute_tool       77.89 ms   ERROR  JsonRpcError-32602  ('arguments' must be an object)
├─ chat mcplix-replay-1                   gen_ai.chat                0.03 ms   11,679 in / 232 out
├─ execute_tool audit_invoice_math        gen_ai.execute_tool       83.75 ms   ERROR  ToolErrorReceipt-invalid_decimal  ('4.712%')
├─ chat mcplix-replay-1                   gen_ai.chat                0.03 ms   12,427 in / 136 out
├─ execute_tool audit_cs_reply            gen_ai.execute_tool       85.88 ms   needs_fix  CR-REPLY-01 · CR-REPLY-05  (PII × 3, no apology)
└─ chat mcplix-replay-1                   gen_ai.chat                0.03 ms   13,997 in / 122 out   → confident wrong answer
```

```
invoke_agent MCPlix Receipt Guard v2      gen_ai.invoke_agent     160.88 ms   status ok
├─ chat mcplix-replay-1                   gen_ai.chat                0.02 ms   680 in / 240 out
├─ execute_tool audit_invoice_math        gen_ai.execute_tool       74.74 ms   needs_fix  IR-MATH-05  (stated 1171.10 → expected 1210.97, diff −39.87)
├─ chat mcplix-replay-1                   gen_ai.chat                0.03 ms   1,160 in / 289 out
├─ execute_tool audit_cs_reply            gen_ai.execute_tool       81.85 ms   pass, score 100
└─ chat mcplix-replay-1                   gen_ai.chat                0.03 ms   1,552 in / 210 out   → answer quotes IR-MATH-05 and the exact fix
```

Key span attributes (per Sentry's Agent Tracing manual instrumentation for Python, SDK 3.1.0):

* `gen_ai.invoke_agent` — `gen_ai.operation.name`, `gen_ai.agent.name`, `gen_ai.system_instructions`, `gen_ai.tool.definitions`, `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.conversation.id` (+ `mcplix.run.outcome`, `mcplix.run.chat_calls`, `mcplix.run.tool_calls`, `mcplix.run.tokens_total`)
* `gen_ai.chat` — `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.id`, `gen_ai.provider.name`, `gen_ai.agent.name`, `gen_ai.system_instructions`, `gen_ai.tool.definitions`, `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.response.finish_reasons`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.total_tokens`
* `gen_ai.execute_tool` — `gen_ai.agent.name`, `gen_ai.tool.name`, `gen_ai.tool.description`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`, `sentry.status.message`, `error.type` on failures (+ `mcplix.server.endpoint`, `mcplix.http.status`, `mcplix.receipt.verdict`, `mcplix.receipt.score`, `mcplix.receipt.rule_ids`, `mcplix.tool.error_type`)

The model identifier is `mcplix-replay-1` with provider `mcplix-local-replay` on purpose: Sentry will not invent a dollar cost for a model that does not exist.

---

## Reproduce it (≈ 60 seconds, $0)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt            # sentry-sdk==3.1.0, tiktoken

# a Sentry project with Tracing enabled, free Developer plan
export SENTRY_DSN="https://<key>@<org>.ingest.us.sentry.io/<project>"

python agent_demo.py                       # runs before_v1 then after_v2, sends 16 spans to Sentry
python build_demo.py                       # rebuilds docs/index.html from evidence/run_receipt.json
python agent_demo.py --no-sentry --out /tmp/evidence   # dry run, no spans
```

Notes:

* The two MCPlix MCP servers are on Render's free tier and sleep when idle: the first `initialize`/`tools/list` can take ~50 s.
* `agent_demo.py` calls `sentry_sdk.new_trace()` before each profile so before and after land in separate traces.
* `audit_invoice_math` accepts 3 free calls/day/account; the run uses the deterministic tool as-is (the free taste is display metadata on these servers — do not abuse it).

### Repo layout

```
agent_demo.py            harness: spans, replay policies, grading, token accounting, evidence
mcp_client.py            stdlib-only MCP Streamable HTTP (JSON-RPC 2.0) client
fixtures.py              the invoice, the two reply drafts, argument builders, pre-flight check
build_demo.py            builds docs/index.html (single file, no external requests) from evidence
docs/index.html          the interactive Before/After trace demo (GitHub Pages)
docs/_template.html      demo template (source of index.html)
docs/screenshots/        real Sentry screenshots (AI Agents dashboard, trace, Agent Activity, span)
evidence/run_receipt.json   measured numbers, span IDs, trace IDs, token ledger, ground truth
evidence/receipts.json      raw live MCPlix receipts for all six tool calls
```

## Links

* Live demo — https://imloveleejoy-code.github.io/mcplix-sentry-agent-tracing/
* MCPlix MCP servers — [invoice-receipt-qa-mcp](https://invoice-receipt-qa-mcp.onrender.com/health) · [cs-review-qa-mcp](https://cs-review-qa-mcp.onrender.com/health) · [llms.txt](https://invoice-receipt-qa-mcp.onrender.com/llms.txt)
* Sentry Agent Tracing docs — https://docs.sentry.io/platforms/python/agent-tracing/

*Built at $0 spend for the Sentry Agent Tracing Challenge (`#sentrychallenge`).*
