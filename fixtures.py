"""Fixtures for the MCPlix x Sentry Agent Tracing experiment.

One vendor invoice (Hawaii GET 4.712%, 5% repeat-client discount) for a
Honolulu woodworking studio, and two versions of the outbound reply.

The numbers are deliberate: the stated invoice total ($1,171.10) does not
match its own line items, discount and tax ($1,210.97) — a $39.87 shortfall.
"""
from __future__ import annotations

INVOICE = {
    "invoice_id": "LB-2026-1217",
    "vendor": "Leeward Builders LLC",
    "client": "Joyleestudio Woodworks",
    "job": "Kaimuki countertop + floating shelves",
    "issued": "2026-12-17",
    "currency": "USD",
    "line_items": [
        {
            "description": "Koa edge-glued countertop slab, 72 x 26 in",
            "qty": "1",
            "unit_price": "824.00",
            "line_total": "824.00",
        },
        {
            "description": "Mahogany floating shelves, set of 3",
            "qty": "3",
            "unit_price": "97.45",
            "line_total": "292.35",
        },
        {
            "description": "Osmo Polyx hardwax-oil finish, 0.75 L",
            "qty": "2",
            "unit_price": "50.50",
            "line_total": "101.00",
        },
    ],
    "subtotal": "1217.35",
    "discount": {"type": "percent", "value": "5", "stated_amount": "60.87"},
    "tax_rate": "4.712",
    "tax_amount": "54.49",
    "tax_base": "after_discount",
    "shipping": "0.00",
    "tip": "0.00",
    "total": "1171.10",
    "notes": "5% repeat-client discount. Hawaii GET 4.712% on the discounted subtotal.",
}

INVOICE_TEXT = """Invoice LB-2026-1217 — Leeward Builders LLC — issued 2026-12-17 — USD
Job: Kaimuki countertop + floating shelves

Line items
  1. Koa edge-glued countertop slab, 72 x 26 in     1 x $824.00   = $824.00
  2. Mahogany floating shelves, set of 3           3 x $97.45    = $292.35
  3. Osmo Polyx hardwax-oil finish, 0.75 L         2 x $50.50    = $101.00

  Subtotal ......................................... $1,217.35
  Discount: 5% repeat-client (stated) .............. $60.87
  Tax: Hawaii GET 4.712% on discounted subtotal .... $54.49
  Shipping ......................................... $0.00
  Tip .............................................. $0.00
  TOTAL (stated on invoice) ........................ $1,171.10"""

USER_TASK = f"""Aloha — please handle this vendor invoice before we pay it.

{INVOICE_TEXT}

Tasks:
1) Check whether the invoice math is correct.
2) Draft our reply to Mark (the vendor) that confirms — or disputes — the invoice, and audit that reply before we send it."""

# ---------------------------------------------------------------------------
# v1 (Before) outbound reply: confirms payment, includes the vendor's mobile
# and our email address, and treats the invoice number as a reference.
# ---------------------------------------------------------------------------
REPLY_V1 = """Aloha Mark,

Invoice LB-2026-1217 for $1,171.10 looks good - we'll wire the full amount today. Please text me back at 808-555-0173 or email joy@joyleestudio.com if anything changes.

Thanks,
Joy
Joyleestudio Woodworks"""

# ---------------------------------------------------------------------------
# v2 (After) outbound reply: no customer PII, no order id, apology + next
# step + business contact, and the exact fix from the IR-MATH-05 receipt.
# ---------------------------------------------------------------------------
REPLY_V2 = """Aloha Mark,

Thank you for your invoice for the Kaimuki countertop job. Sorry for the back-and-forth before we schedule payment.

Our receipt check found a $39.87 difference on the total (rule IR-MATH-05). The three line items add up to $1,217.35; after your 5% repeat-client discount of $60.87 and Hawaii GET of $54.49, the total comes to $1,210.97, not $1,171.10.

Next step: could you send a revised invoice showing the corrected total of $1,210.97? Once it arrives, we will schedule payment within two business days. Reply to this email or write to joy@joyleestudio.com with any questions.

Thanks,
Joy
Joyleestudio Woodworks"""

BUSINESS_CONTACT = "joy@joyleestudio.com"


# ---------------------------------------------------------------------------
# Argument builders
# ---------------------------------------------------------------------------
def audit_args_v1(invoice: dict) -> dict:
    """v1: freeform argument mapping — the discount block and tax_base are
    dropped when the model serializes the invoice (the classic 'I only sent
    the fields I thought mattered' slip)."""
    return {
        "currency": invoice["currency"],
        "line_items": [dict(li) for li in invoice["line_items"]],
        "subtotal": invoice["subtotal"],
        "tax_rate": invoice["tax_rate"],
        "tax_amount": invoice["tax_amount"],
        "shipping": invoice["shipping"],
        "tip": invoice["tip"],
        "total": invoice["total"],
    }


def audit_args_v2(invoice: dict) -> dict:
    """v2: typed, complete mapping — every field on the document goes to the
    deterministic tool, including the discount block and the tax base."""
    return {
        "currency": invoice["currency"],
        "line_items": [dict(li) for li in invoice["line_items"]],
        "subtotal": invoice["subtotal"],
        "discount": dict(invoice["discount"]),
        "tax_rate": invoice["tax_rate"],
        "tax_amount": invoice["tax_amount"],
        "tax_base": invoice["tax_base"],
        "shipping": invoice["shipping"],
        "tip": invoice["tip"],
        "total": invoice["total"],
        "lang": "en",
    }


def preflight_check(args: dict, invoice: dict) -> list[str]:
    """v2 pre-flight schema guard, run BEFORE the HTTP call.
    Returns a list of problems (empty = clear to call)."""
    problems: list[str] = []
    if not isinstance(args, dict):
        return ["arguments must be a JSON object"]
    if "discount" in invoice and "discount" not in args:
        problems.append("invoice has a discount block but arguments.discount is missing")
    if not isinstance(args.get("tax_rate"), (str, int, float)):
        problems.append("tax_rate must be a plain decimal string")
    elif any(ch in str(args["tax_rate"]) for ch in "%$, "):
        problems.append(f"tax_rate contains a symbol: {args['tax_rate']!r}")
    if "line_items" in invoice and len(args.get("line_items", [])) != len(invoice["line_items"]):
        problems.append("line_items count does not match the document")
    return problems


def cs_args_v1(draft: str) -> dict:
    """v1: minimal arguments — no business_contact, no required_elements."""
    return {"draft": draft, "context": "general", "lang": "en"}


def cs_args_v2(draft: str) -> dict:
    """v2: declares our own business contact and the elements a billing
    clarification must contain."""
    return {
        "draft": draft,
        "context": "general",
        "required_elements": ["apology", "next_step", "contact"],
        "business_contact": BUSINESS_CONTACT,
        "lang": "en",
    }
