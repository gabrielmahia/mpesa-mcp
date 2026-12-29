"""
mpesa-mcp — MCP server for East African fintech APIs  v0.2.0

Tools — M-Pesa (Safaricom Daraja):
  PAYMENTS
    mpesa_stk_push              — trigger Lipa Na M-Pesa payment prompt
    mpesa_stk_query             — check STK Push status
    mpesa_b2c                   — business disbursement to phone
    mpesa_business_paybill      — B2B payment to paybill number
    mpesa_business_buygoods     — B2B payment to till number
    mpesa_business_pochi        — pay to Pochi la Biashara wallet

  QUERIES
    mpesa_transaction_status    — query any transaction by receipt
    mpesa_account_balance       — query shortcode balance
    mpesa_stk_query             — check STK push status
    mpesa_pull_transactions     — pull C2B reconciliation records
    mpesa_query_org_info        — validate a shortcode name/tariff

  OPERATIONS
    mpesa_reversal              — reverse a transaction
    mpesa_dynamic_qr            — generate Dynamic QR code
    mpesa_tax_remittance        — remit tax to KRA
    mpesa_b2b_express_checkout  — USSD push to till (merchant-to-merchant)

  STANDING ORDERS
    mpesa_ratiba_create         — create M-PESA Ratiba standing order

  BILL MANAGER
    mpesa_bill_manager_optin    — enrol business in Bill Manager
    mpesa_bill_manager_invoice  — create invoice for customer
    mpesa_bill_manager_cancel   — cancel outstanding invoice

  IDENTITY / FRAUD
    mpesa_sim_swap_query        — detect recent SIM swap (fraud signal)
    mpesa_imsi_query            — verify phone registration details

Tools — Africa's Talking:
    sms_send                    — SMS to 1-1000 recipients, 15+ markets
    airtime_send                — airtime top-up, 20+ networks
"""

import base64
import calendar
import contextvars
import datetime
import functools
import hashlib
import inspect
import logging
import math
import os
import re
import threading
import time
from collections import deque
from typing import Annotated

import africastalking
import requests
from fastmcp import FastMCP

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s mpesa-mcp %(message)s")
from . import __version__  # noqa: E402

_log = logging.getLogger("mpesa_mcp")


def _audit_hash(value) -> str:
    """Hash a phone the same way however it was typed (07..., +254..., 254...), so every audit line for one call can be matched."""
    try:
        value = _normalize_phone(str(value))
    except Exception:  # noqa: BLE001 - not a phone we can normalise: hash it as given
        pass
    return hashlib.sha256(str(value).encode()).hexdigest()[:8] + "..."


def _audit(tool, params, outcome):
    safe = {k: (_audit_hash(v) if k in {"phone", "party_a", "party_b", "phone_number"} else str(v)) for k, v in params.items()}
    _log.info("TOOL=%s PARAMS=%s OUTCOME=%s", tool, safe, outcome)
    if outcome == "INITIATED":
        _initiated.set(True)


class ConfigError(RuntimeError):
    """A required environment variable is missing. The message names it and says where to set it."""


def _env(name: str) -> str:
    """os.environ[name] with a message a person can act on (it used to surface as a bare KeyError: 'MPESA_SHORTCODE')."""
    try:
        return os.environ[name]
    except KeyError:
        raise ConfigError(f"{name} is not set. Set it in the server's environment (see the README, Configuration).") from None


_AUDIT_KEYS = ("amount", "phone", "receiver_paybill", "till_number", "receiver_till", "transaction_id", "external_reference", "frequency")
_initiated: contextvars.ContextVar[bool] = contextvars.ContextVar("mpesa_mcp_initiated", default=False)


def _terminal_audit(tool: str):
    """Record how a call that logged INITIATED actually ended, so the trail can be reconciled:
    ACCEPTED, REJECTED:<code or status>, SENT:<n>/FAILED:<m> (SMS), RETURNED (no accepted flag), or FAILED:<ExceptionType> when the call raised
    (the exception is re-raised unchanged; only its type is logged, never its message). A terminal line is written only if INITIATED was logged
    during this very call, so a guard refusal (already audited as BLOCKED_*) or a validation error before INITIATED gets no second line.
    Recipient lists are logged as a count, never as numbers."""
    def deco(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                bound = sig.bind_partial(*args, **kwargs).arguments
            except TypeError:
                bound = {}
            params = {k: bound[k] for k in _AUDIT_KEYS if k in bound}
            if isinstance(bound.get("recipients"), (list, tuple)):
                params["recipients"] = len(bound["recipients"])
            token = _initiated.set(False)
            try:
                try:
                    result = fn(*args, **kwargs)
                except Exception as exc:
                    if _initiated.get():
                        _audit(tool, params, f"FAILED:{type(exc).__name__}")
                    raise
                if _initiated.get() and isinstance(result, dict):
                    if "accepted" in result:
                        outcome = "ACCEPTED" if result["accepted"] else f"REJECTED:{result.get('response_code')}"
                    elif "sent" in result and "failed" in result:
                        outcome = f"SENT:{result['sent']}/FAILED:{result['failed']}"
                    elif "success" in result:
                        outcome = "ACCEPTED" if result["success"] else f"REJECTED:{result.get('status') or 'error'}"
                    else:
                        outcome = "RETURNED"
                    _audit(tool, params, outcome)
                return result
            finally:
                _initiated.reset(token)

        return wrapper
    return deco


# Annotations tell clients which tools are safe to auto-approve (read-only, no side effects).
READ_ONLY = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False}

mcp = FastMCP(
    version=__version__,
    name="mpesa-mcp",
    instructions=(
        "Tools for M-Pesa (Safaricom Daraja) and Africa's Talking APIs. "
        "Covers Kenya mobile payments — STK Push, B2C, B2B, reversals, QR codes, "
        "standing orders, Bill Manager, SIM swap detection — and SMS/airtime across Africa. "
        "Set MPESA_SANDBOX=true for testing. No real money moves in sandbox mode."
    ),
)

# ── Auth & helpers ────────────────────────────────────────────────────────────

_token_cache: dict = {"token": None, "expires_at": 0.0}


def _get_mpesa_token() -> str:
    if time.time() < _token_cache["expires_at"] - 30:
        return _token_cache["token"]  # type: ignore[return-value]
    sandbox = os.environ.get("MPESA_SANDBOX", "true").lower() == "true"
    base = "https://sandbox.safaricom.co.ke" if sandbox else "https://api.safaricom.co.ke"
    key = _env("MPESA_CONSUMER_KEY")
    secret = _env("MPESA_CONSUMER_SECRET")
    creds = base64.b64encode(f"{key}:{secret}".encode()).decode()
    resp = requests.get(
        f"{base}/oauth/v1/generate?grant_type=client_credentials",
        headers={"Authorization": f"Basic {creds}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    _token_cache["token"] = data["access_token"]
    _token_cache["expires_at"] = time.time() + int(data["expires_in"])
    return _token_cache["token"]  # type: ignore[return-value]


# ── Bounded authorization for tools that send money OUT ────────────────────────────────────────────────────────────────────────────────
# A language model can be talked into paying anyone any amount (prompt injection against payment tools is a documented attack on agent payment
# protocols). In LIVE mode these tools therefore need the person's approval through the client (see confirm.py; confirm_send alone is not an independent check) and stay under a per-transaction cap.
DEFAULT_LIVE_CAP_KES = 20_000   # lowered from 100,000 in 0.5.0: assistant-driven payments elsewhere (Brazil) start at a few hundred reais
# The per-transaction cap bounds one payment, not the total: an agent could repeat a capped payment indefinitely. A session budget bounds the TOTAL a server process may
# authorise (India's UPI Reserve Pay and Alipay's agent-payment thresholds bound the aggregate the same way). Counted when a payment is authorised and never refunded
# on failure, because a timed-out call may still have moved money.
DEFAULT_LIVE_BUDGET_KES = 50_000   # lowered from 300,000 in 0.5.0
_spend_lock = threading.Lock()
_spent_kes = 0.0
_events: deque = deque(maxlen=50)   # the server's own record of what the guard authorised or refused (the model cannot edit it)
_authorised_count = 0
_blocked_count = 0


def _is_sandbox() -> bool:
    return os.environ.get("MPESA_SANDBOX", "true").lower() == "true"


def _max_amount() -> int:
    """MPESA_MAX_AMOUNT_KES: per-transaction cap in live mode (default 20,000; 0 or 'none' = no cap, an explicit opt-out)."""
    raw = os.environ.get("MPESA_MAX_AMOUNT_KES", "").strip().lower()
    if not raw:
        return DEFAULT_LIVE_CAP_KES
    if raw in ("0", "none", "unlimited"):
        return 0
    try:
        return max(int(raw), 0)
    except ValueError:
        return DEFAULT_LIVE_CAP_KES


def _session_budget() -> int:
    """MPESA_SESSION_BUDGET_KES: total this server process may authorise in live mode (default 300,000; 0 or 'none' = no budget, an explicit opt-out)."""
    raw = os.environ.get("MPESA_SESSION_BUDGET_KES", "").strip().lower()
    if not raw:
        return DEFAULT_LIVE_BUDGET_KES
    if raw in ("0", "none", "unlimited"):
        return 0
    try:
        return max(int(raw), 0)
    except ValueError:
        return DEFAULT_LIVE_BUDGET_KES


def _reset_session_spend() -> None:
    """Zero the session spend counter and the event record (used by tests; an operator restarts the server instead)."""
    global _spent_kes, _authorised_count, _blocked_count
    with _spend_lock:
        _spent_kes = 0.0
        _authorised_count = _blocked_count = 0
        _events.clear()


def _normalize_recipient(raw) -> str:
    """Kenyan phone numbers in any format become 254XXXXXXXXX; shortcodes and tills stay as digits."""
    t = re.sub(r"[\s+\-()]", "", str(raw))
    if re.fullmatch(r"0[17]\d{8}", t):
        return "254" + t[1:]
    if re.fullmatch(r"[17]\d{8}", t):
        return "254" + t
    return t


def _allowed_recipients() -> set:
    """MPESA_ALLOWED_RECIPIENTS: comma- or space-separated phone numbers, paybills and tills the money-out tools may pay (unset = no restriction)."""
    raw = os.environ.get("MPESA_ALLOWED_RECIPIENTS", "")
    return {_normalize_recipient(x) for x in re.split(r"[,;\s]+", raw) if x.strip()}


def _mask_recipient(r) -> str:
    t = _normalize_recipient(r)
    return t[:4] + "*" * (len(t) - 7) + t[-3:] if len(t) >= 10 else "*" * max(len(t) - 2, 0) + t[-2:]


def _record(tool: str, amount, recipient, outcome: str) -> None:
    """Add to the server's own record (takes the lock itself). Recipients are stored masked."""
    global _authorised_count, _blocked_count
    with _spend_lock:
        _events.append({"time": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"), "tool": tool, "amount": amount, "recipient": _mask_recipient(recipient) if recipient is not None else None, "outcome": outcome})
        if outcome == "AUTHORISED":
            _authorised_count += 1
        else:
            _blocked_count += 1


def _evaluate(amount, confirm_send, recipient, *, check_confirmation=True):
    """The stateless checks, in order: amount, confirmation, per-payment cap, recipient allowlist. Returns (value, code, message); code is None when they all pass. No side effects."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        value = -1
    if not math.isfinite(value) or value <= 0:   # NaN passes every comparison below, and adding it to the session total would switch the budget off
        return value, "BLOCKED_INVALID_AMOUNT", "Amount must be a positive number."
    if check_confirmation and os.environ.get("MPESA_REQUIRE_CONFIRMATION", "true").lower() != "false" and confirm_send is not True:
        return value, "BLOCKED_NO_CONFIRMATION", "Confirmation required: this tool sends money out of the business account. Show the user the recipient and amount, and call again with confirm_send=true only after they explicitly approve."
    cap = _max_amount()
    if cap and value > cap:
        return value, "BLOCKED_OVER_CAP", f"Amount {value:,.0f} exceeds the per-transaction cap of KES {cap:,}. An operator can change it with MPESA_MAX_AMOUNT_KES (0 = no cap)."
    allow = _allowed_recipients()
    if allow and recipient is not None and _normalize_recipient(recipient) not in allow:
        return value, "BLOCKED_RECIPIENT_NOT_ALLOWED", "Recipient is not on this server's allowlist (MPESA_ALLOWED_RECIPIENTS). Do not retry with a different recipient; tell the user. Only an operator can change the list."
    return value, None, None


def _budget_message(value, spent, left, budget) -> str:
    return f"Session budget reached: this server process has already authorised KES {spent:,.0f} of its KES {budget:,} limit, and KES {value:,.0f} more would exceed it (KES {left:,.0f} left). Do not retry; tell the user. Only an operator can raise the limit (MPESA_SESSION_BUDGET_KES; 0 = no budget) or restart the server."


def _refusal(code: str, message: str) -> dict:
    return {"success": False, "sandbox": False, "error": message}


def _preflight(tool: str, amount, recipient=None):
    """Would the guard refuse this payment, ignoring the confirmation? Returns (code, refusal dict) or None. Read-only: it spends nothing and records nothing, so the human is never
    asked to approve a payment that would be refused anyway."""
    if _is_sandbox():
        return None
    value, code, message = _evaluate(amount, True, recipient, check_confirmation=False)
    if code:
        return code, _refusal(code, message)
    budget = _session_budget()
    with _spend_lock:
        spent, left = _spent_kes, max(budget - _spent_kes, 0)
    if budget and spent + value > budget:
        return "BLOCKED_OVER_SESSION_BUDGET", _refusal("BLOCKED_OVER_SESSION_BUDGET", _budget_message(value, spent, left, budget))
    return None


def _guard(tool: str, amount, confirm_send: bool, recipient=None):
    """None if the call may proceed; otherwise the refusal to return to the model. The sandbox is never restricted. recipient is the phone, paybill or till being paid (None where a tool has no free recipient)."""
    global _spent_kes
    if _is_sandbox():
        return None
    value, code, message = _evaluate(amount, confirm_send, recipient)
    if code:
        _audit(tool, {"amount": amount}, code)
        _record(tool, amount, recipient, code)
        return _refusal(code, message)
    budget = _session_budget()
    with _spend_lock:
        over = bool(budget) and _spent_kes + value > budget
        spent, left = _spent_kes, max(budget - _spent_kes, 0)
        if not over:
            _spent_kes += value   # counted whenever a payment is authorised, so the session report is meaningful even with the budget opted out
    if over:
        _audit(tool, {"amount": amount}, "BLOCKED_OVER_SESSION_BUDGET")
        _record(tool, amount, recipient, "BLOCKED_OVER_SESSION_BUDGET")
        return _refusal("BLOCKED_OVER_SESSION_BUDGET", _budget_message(value, spent, left, budget))
    _record(tool, amount, recipient, "AUTHORISED")
    return None


DEFAULT_SMS_RECIPIENT_CAP = 50


def _max_sms_recipients() -> int:
    """MPESA_MAX_SMS_RECIPIENTS: per-call recipient cap in live mode (default 50; 0 or 'none' = no cap, an explicit opt-out)."""
    raw = os.environ.get("MPESA_MAX_SMS_RECIPIENTS", "").strip().lower()
    if not raw:
        return DEFAULT_SMS_RECIPIENT_CAP
    if raw in ("0", "none", "unlimited"):
        return 0
    try:
        return max(int(raw), 0)
    except ValueError:
        return DEFAULT_SMS_RECIPIENT_CAP


def _guard_sms(recipients, confirm_send: bool):
    """None if the SMS may be sent; otherwise the refusal to return to the model. The sandbox is never restricted.
    A model can be talked into messaging anyone (spam, phishing), so in LIVE mode a send needs the user's approval and a recipient cap."""
    if _is_sandbox():
        return None
    count = len(recipients) if isinstance(recipients, (list, tuple)) else 0
    if count == 0:
        _audit("sms_send", {"recipients": count}, "BLOCKED_NO_RECIPIENTS")
        return {"success": False, "sandbox": False, "error": "recipients must be a non-empty list."}
    if os.environ.get("MPESA_REQUIRE_CONFIRMATION", "true").lower() != "false" and confirm_send is not True:
        _audit("sms_send", {"recipients": count}, "BLOCKED_NO_CONFIRMATION")
        return {"success": False, "sandbox": False, "error": "Confirmation required: this tool sends SMS to real people. Show the user the message and the recipients, and call again with confirm_send=true only after they approve."}
    cap = _max_sms_recipients()
    if cap and count > cap:
        _audit("sms_send", {"recipients": count}, "BLOCKED_OVER_CAP")
        return {"success": False, "sandbox": False, "error": f"{count} recipients exceeds the per-call cap of {cap}. An operator can change it with MPESA_MAX_SMS_RECIPIENTS (0 = no cap)."}
    return None


def _mpesa_base() -> str:
    sandbox = os.environ.get("MPESA_SANDBOX", "true").lower() == "true"
    return "https://sandbox.safaricom.co.ke" if sandbox else "https://api.safaricom.co.ke"


def _normalize_phone(phone: str) -> str:
    phone = phone.strip().lstrip("+")
    if phone.startswith("0"):
        phone = "254" + phone[1:]
    elif not phone.startswith("254"):
        phone = "254" + phone
    return phone


def _stk_password(shortcode: str, passkey: str, ts: str) -> str:
    return base64.b64encode(f"{shortcode}{passkey}{ts}".encode()).decode()


def _callback() -> str:
    return _env("MPESA_CALLBACK_URL")


def _result_url() -> str:
    return os.environ.get("MPESA_RESULT_URL", _callback())


def _timeout_url() -> str:
    return os.environ.get("MPESA_TIMEOUT_URL", _callback())


def _at_init():
    africastalking.initialize(username=_env("AT_USERNAME"), api_key=_env("AT_API_KEY"))


# ── PAYMENTS ─────────────────────────────────────────────────────────────────

@mcp.tool(description="Send an M-PESA payment prompt (STK Push) to a customer's phone for them to approve with their PIN. Use when a customer is to pay your business shortcode. The customer must approve on the handset: nothing is taken without their PIN. Returns success, checkout_request_id, merchant_request_id, response code, message and the sandbox flag; success means the prompt was SENT, not that the customer paid, so poll mpesa_stk_query. In live mode it prompts a real phone.", annotations={"title": "M-Pesa STK Push", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_stk_push")
def mpesa_stk_push(
    phone: Annotated[str, "Customer phone (any Kenyan format: +254..., 07..., 254...)"],
    amount: Annotated[int, "Amount in KES (whole number, min 1, max 150000)"],
    account_ref: Annotated[str, "Account reference shown to customer on phone (max 12 chars)"],
    description: Annotated[str, "Transaction description (max 13 chars)"] = "Payment",
) -> dict:
    """
    Trigger M-Pesa STK Push — sends payment prompt to customer's phone.
    Customer enters M-PESA PIN to complete payment.
    Returns CheckoutRequestID; poll mpesa_stk_query after 10-30 seconds.
    """
    if not 1 <= amount <= 150_000:
        return {"error": f"Amount {amount} out of bounds [1, 150000]"}
    shortcode = _env("MPESA_SHORTCODE")
    passkey = _env("MPESA_PASSKEY")
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    phone = _normalize_phone(phone)
    _audit("mpesa_stk_push", {"phone": phone, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/stkpush/v1/processrequest",
        json={
            "BusinessShortCode": shortcode,
            "Password": _stk_password(shortcode, passkey, ts),
            "Timestamp": ts,
            "TransactionType": "CustomerPayBillOnline",
            "Amount": amount,
            "PartyA": phone,
            "PartyB": shortcode,
            "PhoneNumber": phone,
            "CallBackURL": _callback(),
            "AccountReference": account_ref[:12],
            "TransactionDesc": description[:13],
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "success": data.get("ResponseCode") == "0",
        "checkout_request_id": data.get("CheckoutRequestID"),
        "merchant_request_id": data.get("MerchantRequestID"),
        "response_code": data.get("ResponseCode"),
        "message": data.get("CustomerMessage", data.get("ResponseDescription")),
        "sandbox": os.environ.get("MPESA_SANDBOX", "true").lower() == "true",
    }


@mcp.tool(description="Check the status of an STK Push using its checkout_request_id. Use 10 to 30 seconds after mpesa_stk_push to learn whether the customer paid, cancelled or the request is still processing. Returns the Daraja status for that request with the sandbox flag. Read-only.", annotations={"title": "M-Pesa STK Query", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_stk_query(
    checkout_request_id: Annotated[str, "CheckoutRequestID from mpesa_stk_push response"],
) -> dict:
    """
    Check STK Push status. Poll 10-30s after mpesa_stk_push.
    ResultCode 0 = success, 1032 = cancelled, 1037 = timed out.

    IMPORTANT: Daraja's STK Push has a ~60s window and the callback is NOT
    guaranteed to fire if the user dismisses the prompt. Poll this tool 2-3
    times across that window before treating silence as failure — a single
    empty response does not mean the payment failed.
    """
    shortcode = _env("MPESA_SHORTCODE")
    passkey = _env("MPESA_PASSKEY")
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/stkpushquery/v1/query",
        json={"BusinessShortCode": shortcode, "Password": _stk_password(shortcode, passkey, ts), "Timestamp": ts, "CheckoutRequestID": checkout_request_id},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    rc = int(data.get("ResultCode", -1))
    status_map = {0: "SUCCESS", 1: "INSUFFICIENT_FUNDS", 1001: "LOCKED", 1019: "EXPIRED", 1032: "CANCELLED_BY_USER", 1037: "TIMEOUT", 2001: "WRONG_PIN"}
    return {"success": rc == 0, "result_code": rc, "status": status_map.get(rc, f"UNKNOWN({rc})"), "description": data.get("ResultDesc")}


# ── M-PESA RATIBA (standing orders) ──────────────────────────────────────────
# Daraja: POST /standingorder/v1/createStandingOrderExternal. A collection, like STK Push: the CUSTOMER approves on their own phone with
# their PIN (Safaricom opts them in and creates the order), so no money leaves the business account and the money-out guard does not apply.
# Because it debits the customer repeatedly, every answer spells out the schedule and the total commitment.
RATIBA_FREQUENCIES = {"one_off": ("1", None), "daily": ("2", ("days", 1)), "weekly": ("3", ("days", 7)), "monthly": ("4", ("months", 1)),
                      "bi_monthly": ("5", None), "quarterly": ("6", ("months", 3)), "half_year": ("7", ("months", 6)), "yearly": ("8", ("months", 12))}
RATIBA_RECEIVERS = {"paybill": ("Standing Order Customer Pay Bill", "4"), "till": ("Standing Order Customer Pay Marchant", "2")}  # Safaricom's spelling


def _ratiba_date(raw: str) -> datetime.date:
    text = str(raw).strip().replace("-", "")
    if not re.fullmatch(r"\d{8}", text):
        raise ValueError(f"date {raw!r} must be YYYY-MM-DD or YYYYMMDD")
    return datetime.datetime.strptime(text, "%Y%m%d").date()


def _add_months(d: datetime.date, n: int) -> datetime.date:
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return d.replace(year=year, month=month, day=min(d.day, calendar.monthrange(year, month)[1]))


def _ratiba_payments(start: datetime.date, end: datetime.date, frequency: str):
    """How many debits the schedule makes, or None where Safaricom's definition is ambiguous (Bi-Monthly)."""
    if frequency == "one_off":
        return 1
    step = RATIBA_FREQUENCIES[frequency][1]
    if step is None:
        return None
    count, k, d = 0, 0, start
    while d <= end and count < 100_000:
        count += 1
        k += 1
        d = start + datetime.timedelta(days=step[1] * k) if step[0] == "days" else _add_months(start, step[1] * k)
    return count


@mcp.tool(description="Create an M-PESA Ratiba standing order: a recurring payment from a customer's M-PESA to your paybill or till (subscriptions, loan or SACCO repayments, school fees). Use when a customer has agreed to pay the same amount on a schedule. Safaricom sends the customer a PIN prompt; nothing is created until they approve on their phone, and the final result arrives at the callback URL. Returns success (the request was ACCEPTED, not yet approved), the response reference, and the schedule: frequency, dates, number of payments and total commitment in KES (null where Safaricom's frequency is ambiguous). Ratiba is a commercial Daraja API: live use needs Safaricom's go-live agreement. In live mode it prompts a real phone.", annotations={"title": "M-Pesa Ratiba (standing order)", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_ratiba_create")
def mpesa_ratiba_create(
    phone: Annotated[str, "Customer phone that pays, any Kenyan format (+254..., 07..., 254...)"],
    amount: Annotated[int, "Amount in KES taken on EACH payment (whole number, 1 to 150000)"],
    standing_order_name: Annotated[str, "Name of the standing order; must be unique for this customer (Safaricom rejects a repeat), 1 to 60 characters"],
    start_date: Annotated[str, "First payment date, YYYY-MM-DD or YYYYMMDD; today or later"],
    end_date: Annotated[str, "Last date the order may run, YYYY-MM-DD or YYYYMMDD; on or after the start date"],
    account_ref: Annotated[str, "Account reference the customer sees, e.g. a loan or member number (1 to 12 characters)"],
    frequency: Annotated[str, "How often: one_off, daily, weekly, monthly, bi_monthly, quarterly, half_year or yearly; Safaricom's codes 1 to 8 are also accepted"] = "monthly",
    receiver_type: Annotated[str, "Where the money goes: paybill (your MPESA_SHORTCODE as a PayBill) or till (as a Buy Goods till)"] = "paybill",
    description: Annotated[str, "Short description; Safaricom keeps the first 13 characters"] = "Standing order",
) -> dict:
    freq = (frequency or "").strip().lower().replace("-", "_").replace(" ", "_")
    freq = {code: name for name, (code, _) in RATIBA_FREQUENCIES.items()}.get(freq, freq)  # Safaricom codes "1".."8", as the earlier version took
    recv = (receiver_type or "").strip().lower()
    try:
        if freq not in RATIBA_FREQUENCIES:
            raise ValueError(f"frequency must be one of {sorted(RATIBA_FREQUENCIES)}")
        if recv not in RATIBA_RECEIVERS:
            raise ValueError("receiver_type must be paybill or till")
        if not isinstance(amount, int) or not 1 <= amount <= 150_000:
            raise ValueError(f"amount {amount} must be a whole number from 1 to 150000")
        name = (standing_order_name or "").strip()
        if not 1 <= len(name) <= 60:
            raise ValueError("standing_order_name must be 1 to 60 characters")
        if not 1 <= len(account_ref or "") <= 12:
            raise ValueError("account_ref must be 1 to 12 characters (Safaricom's limit)")
        start, end = _ratiba_date(start_date), _ratiba_date(end_date)
        if start < datetime.date.today():
            raise ValueError("start_date is in the past")
        if end < start:
            raise ValueError("end_date is before start_date")
    except ValueError as e:
        return {"success": False, "error": str(e)}
    payments = _ratiba_payments(start, end, freq)
    schedule = {"frequency": freq, "amount_kes_each": amount, "start_date": start.isoformat(), "end_date": end.isoformat(), "payments": payments,
                "total_commitment_kes": amount * payments if payments is not None else None,
                "note": "Safaricom's 'Bi-Monthly' is not defined precisely in its documentation, so no count or total is given; confirm with Safaricom before relying on it." if payments is None else "The number of payments is computed from the dates; Safaricom's own schedule is authoritative."}
    shortcode = _env("MPESA_SHORTCODE")
    phone = _normalize_phone(phone)
    tx_type, receiver_code = RATIBA_RECEIVERS[recv]
    _audit("mpesa_ratiba_create", {"phone": phone, "amount": amount, "frequency": freq}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/standingorder/v1/createStandingOrderExternal",
        json={"StandingOrderName": name, "StartDate": start.strftime("%Y%m%d"), "EndDate": end.strftime("%Y%m%d"), "BusinessShortCode": shortcode,
              "TransactionType": tx_type, "ReceiverPartyIdentifierType": receiver_code, "Amount": str(amount), "PartyA": phone, "CallBackURL": _callback(),
              "AccountReference": account_ref, "TransactionDesc": (description or "")[:13], "Frequency": RATIBA_FREQUENCIES[freq][0]},
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    header = data.get("ResponseHeader") or data.get("responseHeader") or {}
    code = str(header.get("responseCode", ""))
    return {"success": code in ("200", "0"), "response_ref_id": header.get("responseRefID"), "response_code": code,
            "message": header.get("responseDescription") or header.get("ResultDesc"),
            "next": "The customer must approve the PIN prompt on their phone; the outcome (TransactionID, status) arrives at MPESA_CALLBACK_URL.",
            "schedule": schedule, "sandbox": os.environ.get("MPESA_SANDBOX", "true").lower() == "true"}



@mcp.tool(description="Send money from your business shortcode to a customer's phone (Business to Customer). Use only when the user has explicitly approved this exact payment. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "M-Pesa B2C", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_b2c")
def mpesa_b2c(
    phone: Annotated[str, "Recipient phone number (any Kenyan format)"],
    amount: Annotated[int, "Amount in KES to send"],
    command_id: Annotated[str, "SalaryPayment | BusinessPayment | PromotionPayment"] = "BusinessPayment",
    remarks: Annotated[str, "Remarks (max 100 chars)"] = "B2C via mpesa-mcp",
    occasion: Annotated[str, "Optional occasion label"] = "",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Business To Customer disbursement — send money from shortcode to phone.
    Use for payroll, NGO field incentives, agent float, survey rewards.
    Result delivered async to MPESA_RESULT_URL.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL env vars.
    """
    blocked = _guard("mpesa_b2c", amount, confirm_send, phone)
    if blocked:
        return blocked
    phone = _normalize_phone(phone)
    _audit("mpesa_b2c", {"phone": phone, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/b2c/v3/paymentrequest",
        json={
            "InitiatorName": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": command_id,
            "Amount": amount,
            "PartyA": _env("MPESA_SHORTCODE"),
            "PartyB": phone,
            "Remarks": remarks[:100],
            "QueueTimeOutURL": _timeout_url(),
            "ResultURL": _result_url(),
            "Occasion": occasion,
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "accepted": data.get("ResponseCode") == "0",
        "conversation_id": data.get("ConversationID"),
        "originator_id": data.get("OriginatorConversationID"),
        "response_code": data.get("ResponseCode"),
        "description": data.get("ResponseDescription"),
        "note": "Funds sent async — result delivered to MPESA_RESULT_URL",
    }


@mcp.tool(description="Pay from your business shortcode directly to another paybill number (B2B PayBill). Use only when the user has explicitly approved this exact payment. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "Business Pay Bill (B2B)", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_business_paybill")
def mpesa_business_paybill(
    receiver_paybill: Annotated[str, "Destination paybill shortcode"],
    amount: Annotated[int, "Amount in KES"],
    account_reference: Annotated[str, "Account number at destination paybill"],
    remarks: Annotated[str, "Transaction remarks"] = "B2B PayBill via mpesa-mcp",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Pay directly from business shortcode to another paybill number.
    Use for supplier payments, utility bills, inter-business transfers.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    """
    blocked = _guard("mpesa_business_paybill", amount, confirm_send, receiver_paybill)
    if blocked:
        return blocked
    _audit("mpesa_business_paybill", {"receiver": receiver_paybill, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/b2b/v1/paymentrequest",
        json={
            "Initiator": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "BusinessPayBill",
            "SenderIdentifierType": "4",
            "RecieverIdentifierType": "4",
            "Amount": amount,
            "PartyA": _env("MPESA_SHORTCODE"),
            "PartyB": receiver_paybill,
            "AccountReference": account_reference,
            "Remarks": remarks,
            "QueueTimeOutURL": _timeout_url(),
            "ResultURL": _result_url(),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "description": data.get("ResponseDescription")}


@mcp.tool(description="Pay from your business shortcode to a till (Buy Goods) number. Use only when the user has explicitly approved this exact payment. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "Business Buy Goods (B2B)", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_business_buygoods")
def mpesa_business_buygoods(
    till_number: Annotated[str, "Destination till number (Buy Goods)"],
    amount: Annotated[int, "Amount in KES"],
    remarks: Annotated[str, "Transaction remarks"] = "B2B BuyGoods via mpesa-mcp",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Pay from business shortcode to a till/buy-goods number.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    """
    blocked = _guard("mpesa_business_buygoods", amount, confirm_send, till_number)
    if blocked:
        return blocked
    _audit("mpesa_business_buygoods", {"till": till_number, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/b2b/v1/paymentrequest",
        json={
            "Initiator": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "BusinessBuyGoods",
            "SenderIdentifierType": "4",
            "RecieverIdentifierType": "2",
            "Amount": amount,
            "PartyA": _env("MPESA_SHORTCODE"),
            "PartyB": till_number,
            "AccountReference": till_number,
            "Remarks": remarks,
            "QueueTimeOutURL": _timeout_url(),
            "ResultURL": _result_url(),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "description": data.get("ResponseDescription")}


@mcp.tool(description="Pay from your business shortcode to a Pochi la Biashara micro-business wallet by phone number. Use only when the user has explicitly approved this exact payment. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "Business to Pochi la Biashara", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_business_pochi")
def mpesa_business_pochi(
    phone: Annotated[str, "Pochi wallet owner phone number"],
    amount: Annotated[int, "Amount in KES"],
    remarks: Annotated[str, "Remarks"] = "Pochi payment via mpesa-mcp",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Pay from business shortcode to a Pochi la Biashara micro-SME wallet.
    Used for micro-enterprise supplier payments and informal sector settlements.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    """
    blocked = _guard("mpesa_business_pochi", amount, confirm_send, phone)
    if blocked:
        return blocked
    phone = _normalize_phone(phone)
    _audit("mpesa_business_pochi", {"phone": phone, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/b2c/v3/paymentrequest",
        json={
            "InitiatorName": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "BusinessPayToBulk",
            "Amount": amount,
            "PartyA": _env("MPESA_SHORTCODE"),
            "PartyB": phone,
            "Remarks": remarks,
            "QueueTimeOutURL": _timeout_url(),
            "ResultURL": _result_url(),
            "Occasion": "PochiPayment",
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "description": data.get("ResponseDescription")}


# ── QUERIES ───────────────────────────────────────────────────────────────────

@mcp.tool(description="Query the status of any M-PESA transaction by its receipt number. Use when you need to confirm what happened to a payment, or to reconcile one against your records after an STK Push, B2C or reversal. Returns the Daraja response for that transaction, whose full details can arrive asynchronously on your result URL. Read-only; it changes nothing.", annotations={"title": "M-Pesa Transaction Status", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_transaction_status(
    transaction_id: Annotated[str, "M-Pesa receipt number e.g. QKL8XXXXXX"],
) -> dict:
    """
    Query status of any M-Pesa transaction by receipt number.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    Result delivered async to MPESA_RESULT_URL.
    """
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/transactionstatus/v1/query",
        json={
            "Initiator": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "TransactionStatusQuery",
            "TransactionID": transaction_id,
            "PartyA": _env("MPESA_SHORTCODE"),
            "IdentifierType": "4",
            "ResultURL": _result_url(),
            "QueueTimeOutURL": _timeout_url(),
            "Remarks": "Status query via mpesa-mcp",
            "Occasion": "",
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "description": data.get("ResponseDescription"), "note": "Result async to MPESA_RESULT_URL"}


@mcp.tool(description="Query the balance of your business M-PESA account (shortcode or till). Use when someone asks how much is in the account. identifier_type 4 (default) means an organisation shortcode. Returns the Daraja response, with the balance delivered on your result URL. Read-only.", annotations={"title": "M-Pesa Account Balance", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_account_balance(
    identifier_type: Annotated[str, "1=MSISDN, 2=Till, 4=Shortcode/Paybill"] = "4",
    remarks: Annotated[str, "Query remarks"] = "Balance query via mpesa-mcp",
) -> dict:
    """
    Query current balance of the business M-Pesa account (shortcode/till).
    Result delivered async to MPESA_RESULT_URL.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    """
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/accountbalance/v1/query",
        json={
            "Initiator": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "AccountBalance",
            "PartyA": _env("MPESA_SHORTCODE"),
            "IdentifierType": identifier_type,
            "Remarks": remarks,
            "QueueTimeOutURL": _timeout_url(),
            "ResultURL": _result_url(),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "description": data.get("ResponseDescription"), "note": "Balance delivered async to MPESA_RESULT_URL"}


@mcp.tool(description="Validate a shortcode and return its registered organisation name and tariff type. Use before paying a paybill or till to confirm who will actually receive the money, which helps catch a mistyped number or a lookalike business name. Returns the Daraja organisation details (registered name and tariff type). Read-only; it changes nothing.", annotations={"title": "Query Org Info", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_query_org_info(
    shortcode: Annotated[str, "Shortcode to validate (paybill or till number)"],
) -> dict:
    """
    Validate a shortcode — returns the registered name and tariff type.
    Use before sending B2B payments to confirm the destination shortcode is correct.
    Prevents accidental payments to wrong paybill numbers.
    """
    token = _get_mpesa_token()
    resp = requests.get(
        f"{_mpesa_base()}/v1/info/details/{shortcode}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "shortcode": shortcode,
        "name": data.get("OrganizationName", data.get("name")),
        "tariff": data.get("TariffDetails", data.get("tariff")),
        "type": data.get("ShortCodeType", data.get("type")),
        "valid": resp.status_code == 200,
        "raw": data,
    }


@mcp.tool(description="Pull C2B transactions in a date range for reconciliation. Use when reconciling payments received. start_date and end_date use YYYY-MM-DD HH:MM:SS; offset pages through results from 0. Returns count, the transactions, the response code and message. Phone numbers in the records may be masked (Safaricom data minimisation, 2026), so reconcile by receipt number or account reference, never by phone. Read-only.", annotations={"title": "Pull C2B Transactions", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_pull_transactions(
    start_date: Annotated[str, "Start date YYYY-MM-DD HH:MM:SS"],
    end_date: Annotated[str, "End date YYYY-MM-DD HH:MM:SS"],
    offset: Annotated[int, "Pagination offset (0-based)"] = 0,
) -> dict:
    """
    Pull all C2B transactions for reconciliation within a date range.
    Returns customer payments to your shortcode for audit and reconciliation.
    Max range: 48 hours per call. Max 10,000 records per call.
    """
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/pulltransactions/v1/query",
        json={
            "ShortCode": _env("MPESA_SHORTCODE"),
            "StartDate": start_date,
            "EndDate": end_date,
            "OffSetValue": str(offset),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    transactions = data.get("Data", [])
    return {
        "count": len(transactions),
        "transactions": transactions,
        "response_code": data.get("ResponseCode"),
        "message": data.get("ResponseMessage"),
    }


# ── OPERATIONS ────────────────────────────────────────────────────────────────

@mcp.tool(description="Reverse an erroneous M-PESA transaction by its receipt number. Use only when the user has explicitly approved reversing this exact transaction. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "M-Pesa Reversal", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_reversal")
def mpesa_reversal(
    transaction_id: Annotated[str, "M-Pesa receipt to reverse e.g. QKL8XXXXXX"],
    amount: Annotated[int, "Amount to reverse in KES"],
    remarks: Annotated[str, "Reason for reversal"] = "Reversal via mpesa-mcp",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Reverse an erroneous M-Pesa transaction.
    Use when a payment was sent to the wrong number or wrong amount.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    Result delivered async to MPESA_RESULT_URL.
    """
    blocked = _guard("mpesa_reversal", amount, confirm_send)
    if blocked:
        return blocked
    _audit("mpesa_reversal", {"transaction_id": transaction_id, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/reversal/v1/request",
        json={
            "Initiator": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "TransactionReversal",
            "TransactionID": transaction_id,
            "Amount": amount,
            "ReceiverParty": _env("MPESA_SHORTCODE"),
            "RecieverIdentifierType": "4",
            "ResultURL": _result_url(),
            "QueueTimeOutURL": _timeout_url(),
            "Remarks": remarks,
            "Occasion": "",
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "description": data.get("ResponseDescription"), "note": "Result async to MPESA_RESULT_URL"}


@mcp.tool(description="Generate a dynamic M-PESA QR code for a specific amount and reference. Use when a customer should pay by scanning. Returns qr_base64 (a PNG), qr_data_url usable in an HTML img tag, and the merchant, amount and reference. The QR encodes the amount you pass, so check it before showing it to a customer. Read-only; it changes nothing.", annotations={"title": "Dynamic QR Code", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def mpesa_dynamic_qr(
    merchant_name: Annotated[str, "Business/merchant name to display on QR"],
    amount: Annotated[int, "Amount in KES to encode in QR"],
    ref_no: Annotated[str, "Transaction reference number"],
    trx_code: Annotated[str, "BG=Buy Goods, PB=Paybill, WA=Wallet, SM=Send Money, SB=Lipa Shortcode"] = "PB",
    qr_size: Annotated[int, "QR image size in pixels (300-1000)"] = 400,
) -> dict:
    """
    Generate a Dynamic M-PESA QR code for a specific payment amount.
    Customer scans QR with their M-PESA app — amount pre-fills automatically.
    Returns base64-encoded QR image. Use for receipts, invoices, POS displays.
    """
    token = _get_mpesa_token()
    cpi = _env("MPESA_SHORTCODE")
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/qrcode/v1/generate",
        json={
            "MerchantName": merchant_name,
            "RefNo": ref_no,
            "Amount": str(amount),
            "TrxCode": trx_code,
            "CPI": cpi,
            "Size": str(qr_size),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    qr_b64 = data.get("QRCode", "")
    return {
        "success": bool(qr_b64),
        "qr_base64": qr_b64,
        "qr_data_url": f"data:image/png;base64,{qr_b64}" if qr_b64 else None,
        "merchant": merchant_name,
        "amount": amount,
        "ref": ref_no,
        "note": "qr_base64 contains a PNG image. qr_data_url can be used in HTML <img src=>",
    }


@mcp.tool(description="Remit tax from your M-PESA business account to the Kenya Revenue Authority. Use only when the user has explicitly approved this exact remittance. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "Tax Remittance to KRA", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_tax_remittance")
def mpesa_tax_remittance(
    amount: Annotated[int, "Tax amount in KES"],
    account_reference: Annotated[str, "KRA Payment Registration Number (PRN)"],
    remarks: Annotated[str, "Remittance remarks"] = "Tax remittance via mpesa-mcp",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Remit tax directly from M-PESA business account to Kenya Revenue Authority.
    Provide the KRA Payment Registration Number (PRN) as account_reference.
    KRA shortcode: 572572. Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    """
    blocked = _guard("mpesa_tax_remittance", amount, confirm_send)
    if blocked:
        return blocked
    KRA_SHORTCODE = "572572"
    _audit("mpesa_tax_remittance", {"amount": amount, "prn": account_reference}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/b2b/v1/remittax",
        json={
            "Initiator": _env("MPESA_INITIATOR_NAME"),
            "SecurityCredential": _env("MPESA_SECURITY_CREDENTIAL"),
            "CommandID": "PayTaxToKRA",
            "SenderIdentifierType": "4",
            "RecieverIdentifierType": "4",
            "Amount": amount,
            "PartyA": _env("MPESA_SHORTCODE"),
            "PartyB": KRA_SHORTCODE,
            "AccountReference": account_reference,
            "Remarks": remarks,
            "QueueTimeOutURL": _timeout_url(),
            "ResultURL": _result_url(),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("ResponseCode") == "0", "conversation_id": data.get("ConversationID"), "kra_shortcode": KRA_SHORTCODE, "prn": account_reference, "description": data.get("ResponseDescription")}


@mcp.tool(description="Start a B2B Express Checkout: a USSD push to another merchant's till so they approve a payment from your account. Use only when the user has explicitly approved this exact payment. MOVES MONEY: in live mode the person approves this exact payment through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns success, the Daraja response and the sandbox flag, or a refusal saying what is missing; the final result arrives asynchronously on your result URL.", annotations={"title": "B2B Express Checkout", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_b2b_express")
def mpesa_b2b_express_checkout(
    receiver_till: Annotated[str, "Recipient till number"],
    amount: Annotated[int, "Amount in KES"],
    account_reference: Annotated[str, "Account reference for the transaction"],
    remarks: Annotated[str, "Remarks"] = "B2B Express via mpesa-mcp",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Initiate USSD Push to till — enables merchant-to-merchant payments.
    Recipient merchant receives a USSD prompt to confirm payment from their till.
    Use for wholesale supplier payments between Lipa Na M-PESA merchants.
    Requires MPESA_INITIATOR_NAME and MPESA_SECURITY_CREDENTIAL.
    """
    blocked = _guard("mpesa_b2b_express_checkout", amount, confirm_send, receiver_till)
    if blocked:
        return blocked
    _audit("mpesa_b2b_express", {"till": receiver_till, "amount": amount}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/mpesa/b2b/v1/paymentrequest",
        json={
            "primaryShortCode": _env("MPESA_SHORTCODE"),
            "receiverShortCode": receiver_till,
            "amount": str(amount),
            "paymentRef": account_reference,
            "callbackUrl": _callback(),
            "partnerName": remarks,
            "RequestRefID": f"MEXP{int(time.time())}",
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"accepted": data.get("responseCode") == "0", "conversation_id": data.get("conversationId"), "description": data.get("responseDescription")}


# ── STANDING ORDERS ───────────────────────────────────────────────────────────


@mcp.tool(description="Enrol your business in M-PESA Bill Manager, a one-time setup for sending invoices with payment links. Use before creating invoices. Takes the notification email and an optional logo and callback URL. Returns the Daraja response. Changes your Bill Manager registration.", annotations={"title": "Bill Manager — Opt In", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_bill_manager_optin(
    email: Annotated[str, "Business email for Bill Manager notifications"],
    logo_url: Annotated[str, "HTTPS URL to your business logo (PNG/JPG)"] = "",
    callback_url: Annotated[str, "Callback URL for Bill Manager events"] = "",
) -> dict:
    """
    Enrol your business in M-PESA Bill Manager.
    Must be called once before creating invoices.
    After opt-in, customers can pay your invoices directly via M-PESA.
    """
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/v1/billmanager-invoice/optin",
        json={
            "shortcode": _env("MPESA_SHORTCODE"),
            "email": email,
            "officialContact": os.environ.get("MPESA_OFFICIAL_CONTACT", ""),
            "sendReminders": "1",
            "logo": logo_url,
            "callbackurl": callback_url or _callback(),
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"success": data.get("rescode") == "200", "message": data.get("resmsg"), "raw": data}


@mcp.tool(description="Create a Bill Manager invoice: the customer receives an SMS with the amount and a way to pay. Use when billing a customer. Sends an SMS to the customer's phone in live mode, so have the user approve the customer, amount and due date first. Returns the Daraja response for the invoice.", annotations={"title": "Bill Manager — Create Invoice", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("mpesa_bill_manager_invoice")
def mpesa_bill_manager_invoice(
    external_ref: Annotated[str, "Your internal invoice/reference number"],
    billing_ref: Annotated[str, "Customer billing account reference"],
    invoice_name: Annotated[str, "Invoice description shown to customer"],
    amount: Annotated[float, "Invoice amount in KES"],
    due_date: Annotated[str, "Payment due date YYYY-MM-DD"],
    phone: Annotated[str, "Customer phone to receive SMS notification"],
    account_ref: Annotated[str, "Account reference for the payment"] = "",
) -> dict:
    """
    Create a Bill Manager invoice — customer receives SMS with payment link.
    They can pay directly via M-PESA by clicking the link or using the paybill.
    Returns invoice ID. Use mpesa_bill_manager_cancel to void outstanding invoices.
    """
    phone = _normalize_phone(phone)
    _audit("mpesa_bill_manager_invoice", {"phone": phone, "amount": amount, "ref": external_ref}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/v1/billmanager-invoice/single-invoicing",
        json={
            "externalReference": external_ref,
            "billingRef": billing_ref,
            "invoiceName": invoice_name,
            "invoiceItems": [],
            "amount": str(amount),
            "accountReference": account_ref or billing_ref,
            "invoiceDueDate": due_date,
            "sendReminders": True,
            "remindersSendTimes": 1,
            "dueReminder": "0",
            "ReceiverPhoneNumber": phone,
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"success": data.get("rescode") == "200", "invoice_id": external_ref, "message": data.get("resmsg"), "customer_phone": phone}


@mcp.tool(description="Cancel an outstanding Bill Manager invoice by its external reference. Use when an invoice was raised in error or is no longer due. Returns the Daraja response. Cancels the invoice, so have the user approve it first; the customer will no longer be able to pay it, and a cancelled invoice cannot be restored through this tool.", annotations={"title": "Bill Manager — Cancel Invoice", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True})
@_terminal_audit("mpesa_bill_manager_cancel")
def mpesa_bill_manager_cancel(
    external_reference: Annotated[str, "The externalReference used when creating the invoice"],
) -> dict:
    """
    Cancel an outstanding Bill Manager invoice.
    Customer will no longer be able to pay the cancelled invoice.
    Use when an order is cancelled or a duplicate invoice was created.
    """
    _audit("mpesa_bill_manager_cancel", {"ref": external_reference}, "INITIATED")
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/v1/billmanager-invoice/cancel-single-invoice",
        json={"externalReference": external_reference},
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return {"success": data.get("rescode") == "200", "cancelled_ref": external_reference, "message": data.get("resmsg")}


# ── IDENTITY / FRAUD PREVENTION ───────────────────────────────────────────────

@mcp.tool(description="Check whether a phone number's SIM was recently swapped, a fraud signal before sending money. Use before a disbursement to an unfamiliar or high-value recipient. This queries personal data about a subscriber: do so only with a lawful basis and any consent required under the Data Protection Act 2019. Returns phone, swap_detected, last_swap_date, a risk level (HIGH if swapped) and a recommendation. Read-only.", annotations={"title": "SIM Swap Query", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_sim_swap_query(
    phone: Annotated[str, "Phone number to check for SIM swap activity"],
) -> dict:
    """
    Check if a phone number's SIM card was recently swapped.
    Critical fraud prevention signal — SIM swaps often precede account takeovers.
    Use before high-value B2C disbursements to verify recipient identity is stable.
    Returns swap status and last swap date.
    """
    phone = _normalize_phone(phone)
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/v1/sim-swap/status",
        json={"MobileNumber": phone},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "phone": phone,
        "swap_detected": data.get("SimSwapStatus") == "SWAPPED",
        "last_swap_date": data.get("LastSwapDate"),
        "risk_level": "HIGH" if data.get("SimSwapStatus") == "SWAPPED" else "LOW",
        "recommendation": "Verify identity via alternative channel before disbursing" if data.get("SimSwapStatus") == "SWAPPED" else "SIM stable — proceed normally",
        "raw": data,
    }


@mcp.tool(description="Verify a Safaricom number: registration date, SIM age, last swap date and a hashed IMSI, with risk indicators (recently swapped; SIM age below 30 as returned by the API). Use for identity or fraud checks before onboarding or paying. This queries personal data about a subscriber: do so only with a lawful basis and any consent required under the Data Protection Act 2019. Returns those fields and the risk indicators. Read-only.", annotations={"title": "IMSI Query — Phone Verification", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def mpesa_imsi_query(
    phone: Annotated[str, "Phone number to verify"],
) -> dict:
    """
    Verify a Safaricom number — returns registration date, SIM age, last swap, and hashed IMSI.
    Enhanced KYC/AML signal for financial services compliance.
    Older SIMs with no recent swaps have lower fraud risk.
    Returns data suitable for risk scoring without exposing raw IMSI.
    """
    phone = _normalize_phone(phone)
    token = _get_mpesa_token()
    resp = requests.post(
        f"{_mpesa_base()}/v1/sim-swap/query",
        json={"MobileNumber": phone},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "phone": phone,
        "registration_date": data.get("RegistrationDate"),
        "sim_age_days": data.get("SimAge"),
        "last_swap_date": data.get("LastSwapDate"),
        "hashed_imsi": data.get("HashedIMSI"),
        "risk_indicators": {
            "recently_swapped": bool(data.get("LastSwapDate")),
            "young_sim": (int(data.get("SimAge", 9999)) < 30),
        },
    }


# ── AFRICA'S TALKING ─────────────────────────────────────────────────────────

@mcp.tool(description="Send an SMS to a list of recipients through Africa's Talking (at most MPESA_MAX_SMS_RECIPIENTS per call, default 50). Use only when the user has explicitly approved this exact message and recipient list. SENDS TO REAL PEOPLE: in live mode the person approves this exact message and recipient list through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses more recipients than the per-call cap (MPESA_MAX_SMS_RECIPIENTS, default 50); the sandbox is never restricted. Returns the number sent and failed, any failures, a summary and per-recipient status, cost and id, or a refusal saying what is missing. Sending cannot be undone.", annotations={"title": "Send SMS", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("sms_send")
def sms_send(
    message: Annotated[str, "SMS message text. Unicode supported (Kiswahili etc.)"],
    recipients: Annotated[list[str], "Phone numbers in E.164 format e.g. ['+254712345678']"],
    sender_id: Annotated[str, "Optional pre-registered alphanumeric sender ID"] = "",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved sending this exact message to these recipients."] = False,
) -> dict:
    """
    Send SMS to 1-1000 recipients via Africa's Talking.
    Works across Kenya, Nigeria, Ghana, Tanzania, Uganda, Rwanda and 15+ more.
    Returns per-recipient status and cost breakdown.
    """
    blocked = _guard_sms(recipients, confirm_send)
    if blocked:
        return blocked
    _audit("sms_send", {"recipients": len(recipients)}, "INITIATED")
    _at_init()
    sms = africastalking.SMS
    kwargs: dict = {"message": message, "recipients": recipients}
    if sender_id:
        kwargs["sender_id"] = sender_id
    response = sms.send(**kwargs)
    data = response["SMSMessageData"]
    results = data["Recipients"]
    success_count = sum(1 for r in results if r["status"] == "Success")
    return {
        "sent": success_count,
        "failed": len(results) - success_count,
        "failures": [{"number": r["number"], "status": r["status"]} for r in results if r["status"] != "Success"],
        "summary": data.get("Message", ""),
        "results": [{"number": r["number"], "status": r["status"], "cost": r.get("cost"), "id": r.get("messageId")} for r in results],
    }


# E.164 country prefix -> ISO currency. Used to catch the silent-wrong-amount
# failure: an agent topping up a +255 (TZS) number while currency_code is left at
# the KES default would previously send the wrong denomination with no error.
_COUNTRY_CURRENCY = {
    "254": "KES", "255": "TZS", "256": "UGX", "250": "RWF", "257": "BIF",
    "234": "NGN", "233": "GHS", "27": "ZAR", "251": "ETB", "265": "MWK",
    "260": "ZMW", "225": "XOF", "237": "XAF",
}


def _airtime_problem(phone, currency_code) -> dict | None:
    """Why this top-up must not be sent, or None. A number without its country code is refused: 0712345678 is valid in several countries, and a local number such as 272345678
    (Ghana) starts like another country's code, so the currency check would be skipped or would name the wrong currency."""
    if not re.fullmatch(r"\+[1-9][0-9]{9,14}", re.sub(r"[ \-()]", "", str(phone))):
        return {"success": False, "error": "The phone number needs its country code, starting with +, for example +254712345678. No airtime was sent."}
    code, expected = str(currency_code).upper(), _expected_currency(phone)
    if expected and code != expected:
        return {
            "success": False,
            "error": (f"Currency mismatch: {phone} is a {expected} country but "
                      f"currency_code='{currency_code}'. Pass currency_code='{expected}' "
                      f"with the amount denominated in {expected}. No airtime was sent."),
            "expected_currency": expected,
            "provided_currency": code,
        }
    return None


def _expected_currency(phone: str) -> str | None:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    for length in (3, 2):
        if digits[:length] in _COUNTRY_CURRENCY:
            return _COUNTRY_CURRENCY[digits[:length]]
    return None


@mcp.tool(description="Send airtime to a phone (Safaricom, Airtel, MTN, Vodafone and others) in a currency. Use only when the user has explicitly approved this exact top-up. MOVES MONEY: in live mode the person approves this exact top-up through the client (a client that cannot show that prompt is refused by default; only in the opt-in param and auto modes is confirm_send=true, set only after the user approves, the fallback), and it refuses amounts above the per-transaction cap (MPESA_MAX_AMOUNT_KES, default KES 20,000); the sandbox is never restricted. Returns the Africa's Talking response or a refusal saying what is missing.", annotations={"title": "Send Airtime", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True})
@_terminal_audit("airtime_send")
def airtime_send(
    phone: Annotated[str, "Recipient phone in E.164 format e.g. '+254712345678'"],
    amount: Annotated[str, "Amount as string e.g. '50'. Denominated in currency_code, NOT always KES."],
    currency_code: Annotated[str, "ISO currency: KES, TZS, UGX, RWF, NGN, GHS, ZAR, ETB, MWK, ZMW. MUST match the recipient's country — a mismatch is rejected, not silently sent."] = "KES",
    confirm_send: Annotated[bool, "Required in live mode: set true ONLY after the user has explicitly approved this exact payment (recipient and amount). Ignored in sandbox."] = False,
) -> dict:
    """
    Send airtime top-up to MTN/Safaricom/Airtel/Vodafone subscribers.
    Use for NGO field incentives, survey rewards, agent payouts.

    Currency is validated against the recipient's country code. Sending a KES
    amount to a Tanzanian number is rejected with the correct currency named,
    rather than topping up the wrong denomination silently.

    No real airtime sent in sandbox mode (AT_USERNAME=sandbox).
    """
    problem = _airtime_problem(phone, currency_code)   # before the guard, so a refused top-up does not use up the session budget
    if problem:
        return problem
    blocked = _guard("airtime_send", amount, confirm_send, phone)
    if blocked:
        return blocked
    _audit("airtime_send", {"phone": phone, "amount": amount}, "INITIATED")
    _at_init()
    at = africastalking.Airtime
    response = at.send(phone_number=phone, amount=amount, currency_code=currency_code)
    recipients = response.get("responses", [])
    if recipients:
        r = recipients[0]
        return {"success": r.get("status") == "Success", "status": r.get("status"), "amount": r.get("amount"), "request_id": r.get("requestId"), "error": r.get("errorMessage") if r.get("status") != "Success" else None}
    return {"success": False, "error": "No response from API", "raw": response}


# ── Entry point ───────────────────────────────────────────────────────────────


@mcp.tool(description="Returns neutral guidance on choosing a model for these tools; no model is recommended and no benchmark or pricing claims are made. Use when someone asks which model to pair with this server. Takes no arguments. Returns a null recommendation, guidance, a deprecation note and the tool count (23). Read-only.", annotations={"title": "Model Hint", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def get_model_hint() -> dict:
    """
    Returns neutral guidance on choosing a model for these tools (no model is recommended).
    """
    return {
        "recommended_model": None,
        "guidance": (
            "This server does not recommend a specific model and makes no benchmark or pricing claims. Use a model that follows tool schemas reliably, "
            "keep a person approving every money-moving or messaging call (confirm_send), and rehearse in the sandbox first."
        ),
        "deprecated": "Kept for compatibility. Earlier versions returned an unsourced model recommendation with benchmark scores and prices whose dates had passed.",
        "tools_count": 23,
    }

@mcp.tool(description="Report this server session's spending limits and what the server itself has authorised so far. Use before a payment to check the budget left, or after one to verify what was actually authorised, from the server's own record and not the model's account. Returns the per-payment cap, the session budget, spent and remaining, whether a recipient allowlist is active, counts, and the last ten authorisations or refusals with recipients masked. Read-only.", annotations={"title": "M-Pesa Session Report", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def mpesa_session_report() -> dict:
    """The server's own record of this session's spending authority, independent of what the model says it did."""
    cap, budget, allow = _max_amount(), _session_budget(), _allowed_recipients()
    with _spend_lock:
        spent, events, n_auth, n_blocked = _spent_kes, list(_events)[-10:], _authorised_count, _blocked_count
    sandbox = _is_sandbox()
    return {"success": True, "sandbox": sandbox, "limits_apply": not sandbox, "per_transaction_cap_kes": cap or None, "session_budget_kes": budget or None, "spent_kes": spent,
            "remaining_kes": max(budget - spent, 0) if budget else None, "confirmation_required": os.environ.get("MPESA_REQUIRE_CONFIRMATION", "true").lower() != "false",
            "recipient_allowlist_active": bool(allow), "recipients_allowed": len(allow) if allow else None, "authorised_count": n_auth, "blocked_count": n_blocked, "recent": events,
            "note": "Counts since this server process started. Authorised means the guard let the call proceed, not that Safaricom accepted it: use mpesa_transaction_status to confirm a payment."}


from .confirm import HumanConfirmation  # noqa: E402  (registered last: it asks the human before any guarded tool runs)

mcp.add_middleware(HumanConfirmation())


if __name__ == "__main__":
    mcp.run()

def main() -> None:
    """Console entry point."""
    mcp.run()
