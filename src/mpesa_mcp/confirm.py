"""Human confirmation for the money-out tools, through MCP elicitation.

`confirm_send` is a parameter the same model supplies, so it is not an independent check. This middleware asks the HUMAN, through the client, to approve the exact payment before
a guarded tool runs, and sets `confirm_send` itself only after they say yes. It works in both protocol eras:

* MCP 2026-07-28 (multi-round trip): the first leg returns an "input required" result; the client asks the person and re-sends the call with the answer. The approval is BOUND to the
  exact call (a digest of the tool and its arguments is carried in the sealed request state), SINGLE-USE (a nonce is consumed) and SHORT-LIVED, so an agent cannot reuse one tap for a
  different payment or for repeated payments.
* Older eras: `Context.elicit` asks inside the same call.

MPESA_CONFIRM_MODE: `elicit` (default, strict: refuse when the client cannot answer), `auto` (opt-in: ask when the client can
answer, otherwise fall back to the `confirm_send` parameter, which the same model supplies, so it is not an independent check) or
`param` (the old behaviour: the parameter only). The sandbox, and MPESA_REQUIRE_CONFIRMATION=false, are never prompted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from decimal import Decimal, InvalidOperation

import mcp.types as mt
from fastmcp.server.elicitation import AcceptedElicitation
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import InputRequiredToolResult, ToolResult

# Every tool that calls the guard, and the parameter that names who is paid (None: no free recipient). A test pins this set to the source.
GUARDED = {"mpesa_b2c": "phone", "mpesa_business_paybill": "receiver_paybill", "mpesa_business_buygoods": "till_number", "mpesa_business_pochi": "phone",
           "mpesa_b2b_express_checkout": "receiver_till", "airtime_send": "phone", "mpesa_reversal": None, "mpesa_tax_remittance": None}
# Tools that message real people. They cost money and can be used to spam or phish in the operator's name, so in live mode they get the same
# independent human approval as a payment (the model-supplied confirm_send alone is not an independent check).
SMS_TOOLS = ("sms_send",)
CONFIRM_KEY = "mpesa_confirm"
APPROVAL_TTL_SECONDS = 300
_consumed: OrderedDict = OrderedDict()
_consumed_lock = threading.Lock()


def confirm_mode() -> str:
    # Default is strict (fail closed): without a client that can ask the person, a money-out call is refused rather than trusting
    # confirm_send, which the same model supplies. `auto` and `param` remain available as explicit opt-ins. Unknown values are strict too.
    raw = os.environ.get("MPESA_CONFIRM_MODE", "elicit").strip().lower()
    return raw if raw in ("auto", "elicit", "param") else "elicit"


def _digest(tool: str, args: dict) -> str:
    """A digest of the call the human is approving: the tool and every argument except confirm_send."""
    body = {k: v for k, v in sorted((args or {}).items()) if k != "confirm_send"}
    return hashlib.sha256(json.dumps({"tool": tool, "args": body}, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def make_state(tool: str, args: dict, now: float | None = None) -> str:
    return f"{_digest(tool, args)}.{secrets.token_hex(8)}.{int(now if now is not None else time.time())}"


def state_is_valid_and_consume(state, tool: str, args: dict, now: float | None = None) -> bool:
    """True only if the state belongs to THIS exact call, is not expired, and has not been used before. A valid state is consumed, so it works once."""
    try:
        digest, nonce, ts = str(state).split(".")
        age = (now if now is not None else time.time()) - int(ts)
    except ValueError:
        return False
    if digest != _digest(tool, args) or age < 0 or age > APPROVAL_TTL_SECONDS:
        return False
    with _consumed_lock:
        if nonce in _consumed:
            return False
        _consumed[nonce] = True
        while len(_consumed) > 1000:
            _consumed.popitem(last=False)
    return True


# Characters that Python calls printable but that draw as blank space, so they can push text out of view.
_BLANK_LOOKALIKES = "\u115f\u1160\u2800\u3164\uffa0"
_MAX_TEXT = 200


def _visible(value, limit: int | None = _MAX_TEXT) -> str:
    """Text the model supplied, made safe to show: every control, direction, zero-width and blank-lookalike character becomes a visible escape, so the text stays on one line,
    cannot be reordered and cannot hide anything. Backslash is escaped too, so two different values never look the same. A cut is announced with the number of characters left out."""
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch.isprintable() and ch not in _BLANK_LOOKALIKES:
            out.append(ch)
        else:
            out.append(f"\\u{{{ord(ch):04x}}}")
    s = "".join(out)
    s = re.sub(r" {4,}", lambda m: f"\\u{{0020 x{len(m.group())}}}", s)
    return s if limit is None or len(s) <= limit else f"{s[:limit]} [... {len(s) - limit} more characters NOT SHOWN]"


def _quoted(value, limit: int | None = _MAX_TEXT) -> str:
    return f'"{_visible(value, limit)}"' if isinstance(value, str) else _visible(value, limit)


def _payee(value) -> str:
    """A plain number is shown as it is. Anything else is quoted, with every non-ASCII character escaped (other scripts have digits that look like ours)."""
    text = str(value)
    if re.fullmatch(r"\+?[0-9][0-9 \-]*", text) and "  " not in text:
        return text
    return '"' + "".join(c if ord(c) < 128 else f"\\u{{{ord(c):04x}}}" for c in _visible(text)) + '"'


def _describe_sms(args: dict) -> str:
    """What the person is shown for an SMS: every recipient and the whole message, because approving part of it blind defeats the check. Each message line is prefixed, so text inside
    the message cannot pass for part of this prompt."""
    recipients, message = list(args.get("recipients") or []), str(args.get("message", ""))
    lines = ["Approve sending this SMS from your Africa's Talking account?", "", "Tool: sms_send", f"To {len(recipients)} recipient(s): " + ", ".join(_payee(r) for r in recipients)]
    if args.get("sender_id"):
        lines.append(f"Sender ID: {_quoted(args['sender_id'])}")
    lines.append(f"Message ({len(message)} characters, written by the AI):")
    lines += [f"  | {_visible(line, None)}" for line in message.split("\n")]
    lines += _other_settings(args, {"recipients", "message", "sender_id"})
    lines += ["", "Approve only if you asked for exactly this message to exactly these people."]
    return "\n".join(lines)


def _other_settings(args: dict, shown: set) -> list[str]:
    """Every argument not shown elsewhere. The approval covers the whole call, so nothing in it may be left out of the prompt."""
    return [f"  {_visible(k)}: {_quoted(v)}" for k, v in args.items() if k not in shown | {"confirm_send"} and v not in (None, "")]


def _amount_text(args: dict) -> str:
    """The exact amount in its own currency. Never rounded, and never labelled KES when it is not."""
    raw, currency = args.get("amount"), args.get("currency_code") or "KES"
    try:
        value = Decimal(str(raw).strip())
        shown = f"{value:,f}" if value.is_finite() else _quoted(raw)
    except InvalidOperation:
        shown = _quoted(raw)
    return f"{_visible(str(currency).upper(), 12)} {shown}"


def describe(tool: str, args: dict) -> str:
    """What the person is shown. The recipient is shown in full: the person approving is the operator, and masking would defeat the check."""
    if tool in SMS_TOOLS:
        return _describe_sms(args)
    from . import server as s
    param = GUARDED[tool]
    lines = ["Approve this payment from your M-PESA account?", "", f"Tool: {tool}"]
    if param and args.get(param) is not None:
        given, norm = _payee(args[param]), _payee(s._normalize_recipient(args[param]))
        lines.append(f"Pay to: {given}" + (f" (= {norm})" if norm != given else ""))
    lines.append(f"Amount: {_amount_text(args)}")
    if args.get("transaction_id") not in (None, ""):
        receipt = str(args["transaction_id"])
        lines.append(f"Transaction id: {receipt if receipt.isascii() and receipt.isalnum() else _quoted(receipt)}")
    in_kes = str(args.get("currency_code") or "KES").upper() == "KES"
    if not in_kes:
        lines.append("Note: this is not in KES. The spending limits compare the number only and do not convert currency.")
    budget = s._session_budget()
    if budget and in_kes:
        try:
            lines.append(f"Session budget left after this: KES {max(budget - s._spent_kes - float(args.get('amount')), 0):,.0f}")
        except (TypeError, ValueError):
            pass
    other = _other_settings(args, {param, "amount", "currency_code", "transaction_id"})
    if other:
        lines += ["", "Text and settings supplied by the AI (not verified):", *other]
    lines += ["", "Approve only if you asked for exactly this payment."]
    return "\n".join(lines)


def _result(refusal: dict) -> ToolResult:
    return ToolResult(structured_content=refusal)


def _client_can_confirm(ctx) -> bool:
    try:
        return bool(ctx.session.check_client_capability(mt.ClientCapabilities(elicitation=mt.ElicitationCapability())))
    except Exception:  # noqa: BLE001  any failure to learn the capability means we cannot rely on a prompt
        return False


def _is_modern(ctx) -> bool:
    check = getattr(ctx, "_is_modern_protocol", None)   # private in FastMCP; a test exercises it with a real client so a change breaks loudly
    return bool(check()) if callable(check) else False


def _refuse(s, tool, args, param, code, message) -> ToolResult:
    if tool in SMS_TOOLS:   # no amount to record: audit the refusal with the recipient count (the session ledger is for payments)
        s._audit(tool, {"recipients": len(args.get("recipients") or [])}, code)
        return _result(s._refusal(code, message))
    s._audit(tool, {"amount": args.get("amount")}, code)
    s._record(tool, args.get("amount"), args.get(param) if param else None, code)
    return _result(s._refusal(code, message))


class HumanConfirmation(Middleware):
    async def on_call_tool(self, context, call_next):
        from . import server as s
        tool = context.message.name
        mode = confirm_mode()
        sms = tool in SMS_TOOLS
        if (tool not in GUARDED and not sms) or mode == "param" or s._is_sandbox() or os.environ.get("MPESA_REQUIRE_CONFIRMATION", "true").lower() == "false":
            return await call_next(context)
        args = dict(context.message.arguments or {})
        param = GUARDED.get(tool)
        if sms:   # an empty list or one over the per-call cap is refused anyway: do not ask the person to approve it
            refused = s._guard_sms(args.get("recipients"), True)
            if refused:
                return _result(refused)
            early = None
        else:
            problem = s._airtime_problem(args.get("phone"), args.get("currency_code") or "KES") if tool == "airtime_send" else None
            if problem:
                return _result(problem)
            early = s._preflight(tool, args.get("amount"), args.get(param) if param else None)
        if early:   # refused anyway: do not ask the person to approve it
            return _refuse(s, tool, args, param, early[0], early[1]["error"])
        ctx = context.fastmcp_context
        noun = "SMS" if sms else "payment"
        if not _client_can_confirm(ctx):
            if mode == "elicit":
                return _refuse(s, tool, args, param, "BLOCKED_NO_CONFIRMATION_CHANNEL", f"This server requires the person to confirm each {noun} through the client (MPESA_CONFIRM_MODE=elicit), and this client cannot show a confirmation prompt.")
            return await call_next(context)   # auto: fall back to the confirm_send parameter
        prompt = describe(tool, args)
        if _is_modern(ctx):
            response = (getattr(ctx, "input_responses", None) or {}).get(CONFIRM_KEY)
            if response is None or not state_is_valid_and_consume(getattr(ctx, "request_state", None), tool, args):
                schema = {"type": "object", "properties": {"approve": {"type": "boolean", "title": f"Approve this {noun}", "description": f"Tick to approve exactly this {noun}."}}, "required": ["approve"]}
                return InputRequiredToolResult(mt.InputRequiredResult(input_requests={CONFIRM_KEY: mt.ElicitRequest(params=mt.ElicitRequestFormParams(message=prompt, requested_schema=schema))}, request_state=make_state(tool, args)))
            approved = getattr(response, "action", None) == "accept" and bool((getattr(response, "content", None) or {}).get("approve"))
        else:
            answer = await ctx.elicit(prompt, response_type=bool)
            approved = isinstance(answer, AcceptedElicitation) and answer.data is True
        if not approved:
            return _refuse(s, tool, args, param, "BLOCKED_DECLINED_BY_HUMAN", f"The person declined this {noun}. Do not retry; ask them what they want.")
        approved_message = context.message.model_copy(update={"arguments": {**args, "confirm_send": True}})
        return await call_next(context.copy(message=approved_message))
