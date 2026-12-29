# Changelog — mpesa-mcp

## Unreleased

## 0.7.5 (2026-12-29)

### Security
- **The approval prompt can no longer be forged by the text it shows.** `remarks` and the other free-text arguments come from the model, and were printed as they were. A line break could add a second "Pay to" and "Amount" line, and blank-looking or direction-changing characters could push or reorder what the person read. Such characters are now shown as visible escapes, each free-text value stays on one quoted line, and they appear in a section marked as supplied by the AI. Attack classes from "Approve What, Exactly?" (arXiv 2610.21063).
- **The prompt now shows the whole call.** Airtime amounts were always labelled KES, even when `currency_code` was another currency. SMS prompts listed ten recipients and 600 characters. Amounts were rounded. The prompt now shows the real currency, the exact amount, every recipient, the full message and every other argument.
- **Airtime needs the full international number.** A number without its country code skipped the currency check, or matched another country (a Ghanaian local number starting 27 looked South African). It is now refused before the person is asked. Edge case suggested by @kushdab.
- **An amount of `nan` is refused.** It passed the cap and turned the session budget off for the rest of the session. It was reachable through `airtime_send`, whose amount is text. In the default mode each payment still needed the person's approval.

### Docs
- Safaricom now masks customer phone numbers in M-PESA notifications (since 24 March 2026, extending to merchant and bank flows during 2026). The README and the `mpesa_pull_transactions` description now say to reconcile by receipt number, request/conversation ID or account reference, never by phone. No code change.

## 0.7.4 (2026-11-10)

### Security
- Raised the minimum versions of dependencies whose older releases have known vulnerabilities: requests>=2.33.0. Found by an OSV audit of the declared floors: at the previous floors pip would keep an already-installed vulnerable `fastmcp`, `requests`, `pydantic` or `python-dotenv`. All 33 servers were installed with these dependencies pinned at the new floors and expose exactly the same tools; no code change.

## 0.7.3 (2026-11-10)

### Documentation (the text models and registries read)
- Nine tool descriptions (and `glama.json`, which mirrors them) still said live tools "need `confirm_send=true`" with a default cap of KES 100,000. They now say what ships: the person approves each payment, SMS or top-up through the client (clients that cannot prompt are refused by default; `confirm_send` is only the fallback in the opt-in `param` and `auto` modes) and the default cap is KES 20,000 per payment. `sms_send` no longer claims "up to 1,000 recipients" (the per-call cap defaults to 50), in its description, `glama.json` and the README table. Two stale code comments corrected. No behaviour change.

## 0.7.2 (2026-11-10)

### Documentation (corrects safety text on the PyPI page)
- The opening paragraph still said live tools "need `confirm_send=true`" with a default cap of KES 100,000. The shipped behaviour is the person's approval through the client (clients that cannot prompt are refused by default) and a default cap of KES 20,000 per payment, 50,000 per session. The "Confirmation" bullet presented the model-supplied flag as the safeguard and the session-budget bullet still said 300,000. Reported on 2026-10-29; no code change.

## 0.7.1 (2026-11-10)

### Security
- **`sms_send` now needs the person's approval too.** It was not covered by the human-confirmation middleware: its only live-mode check was the model-supplied `confirm_send`, so (reproduced against the installed 0.7.0 on 2026-11-10, live mode, default settings, a client that cannot prompt, Africa's Talking mocked) a model could message up to 50 people per call, repeatedly, with a message of its choosing. In live mode `sms_send` now goes through the same middleware as a payment: the person sees the full message and the recipients (the first ten, then the count), the approval is bound to that exact message and recipient list, works once and expires after five minutes; an empty or over-cap recipient list is refused without asking. Clients that cannot show a prompt are refused by default (`MPESA_CONFIRM_MODE=elicit`); `auto` and `param` remain explicit opt-ins. The sandbox is never prompted.
- The other eight guarded tools were re-tested against the installed 0.7.0 and hold.

## 0.7.0 (2026-11-08)

### Security
- **Human confirmation now fails closed by default.** `MPESA_CONFIRM_MODE` defaults to `elicit`: in live mode, a money-out call from a client that cannot ask the person is refused, even with `confirm_send=true`. Previously the default `auto` fell back to `confirm_send`, which the same model supplies, so a client without elicitation let the model approve its own payments (reproduced on 2026-11-08 with live mode on and Daraja mocked: the payment request was sent). `auto` and `param` remain available as explicit opt-ins; unknown values are treated as strict.

## 0.6.1 (2026-11-07)

### Fixed
- Audit trail: the INITIATED line hashed the normalised phone and the closing line the phone as typed, so the two lines of one call could not be matched. Phones are now normalised before hashing in every line.

## 0.6.0 (2026-11-07)

### Fixed
- `mpesa_ratiba_create` called an endpoint Daraja does not have (`/v1/ratiba/create`) and sent STK Push fields (Password, Timestamp, PartyB) that Ratiba does not use, so it could not have worked against real Daraja. It now follows Safaricom's documented M-Pesa Ratiba API (`POST /standingorder/v1/createStandingOrderExternal`).

### Changed
- Every documented field is validated before any request (dates, start not in the past, end after start, amount 1 to 150000, account reference up to 12 characters, frequency, receiver type).
- New `receiver_type` (`paybill` or `till`); frequency accepts names (`monthly`) as well as Safaricom's codes (`"4"`), still defaulting to monthly.
- The answer spells out the schedule: number of payments and total commitment in KES (null for Safaricom's ambiguous 'Bi-Monthly'), and says the customer still has to approve the PIN prompt.
- Ratiba is a commercial Daraja API: live use needs Safaricom's go-live agreement.

## 0.5.1
- Dropped Python 3.10, which reached end of life in October 2026: this release requires Python 3.11 or later.

## 0.5.0
- **The person, not the model, confirms each payment.** In live mode the eight money-out tools now ask the human, through the MCP client, to approve the exact payment (recipient shown in full, amount, reference) before anything runs. It uses MCP elicitation in both protocol eras: the 2026-07-28 multi-round-trip pattern, where the approval is bound to the exact call (a digest of the tool and arguments travels in the sealed request state), single-use and expires after five minutes; and `Context.elicit` for older clients. A model's `confirm_send=true` is no longer enough where the client can prompt. Payments the server would refuse anyway (cap, budget, allowlist) never prompt. `MPESA_CONFIRM_MODE`: `auto` (default; falls back to the `confirm_send` parameter when the client cannot answer), `elicit` (strict: refuses when it cannot), `param` (the old behaviour). The sandbox and `MPESA_REQUIRE_CONFIRMATION=false` are never prompted.
- **Behaviour changes** (the package has no known users yet, so these are made now): the default per-payment cap is **20,000 KES** (was 100,000) and the default session budget **50,000 KES** (was 300,000), in line with the small caps assistant-driven payments start at elsewhere; set `MPESA_MAX_AMOUNT_KES` and `MPESA_SESSION_BUDGET_KES` to raise them. Clients that support elicitation now see a prompt for every money-out call. The minimum FastMCP is now 4.1.4.
- Internals: the guard is split into a stateless evaluation, a read-only preflight and the guard that spends; a test pins the set of guarded tools to the source, so a new money tool cannot skip the prompt.
- Tests: 108 (25 new). The middleware was checked by deliberately breaking it seven ways (never asking, treating every answer as yes, accepting any approval state, skipping the state check, and others); each breakage is caught.

## 0.4.6
- **Allowed recipients:** `MPESA_ALLOWED_RECIPIENTS` (comma-separated phone numbers, paybills and tills) restricts the money-out tools to those recipients; anything else is refused and audited as `BLOCKED_RECIPIENT_NOT_ALLOWED`. Phone numbers match in any Kenyan format. Unset means no restriction (nothing changes for existing users). It applies to `mpesa_b2c`, `mpesa_business_paybill`, `mpesa_business_buygoods`, `mpesa_business_pochi`, `mpesa_b2b_express_checkout` and `airtime_send`; reversal and tax remittance have no free recipient.
- **New tool, `mpesa_session_report` (read-only; 24 tools):** the server's own record of the session: limits, spent and remaining, counts, and the last ten authorisations or refusals with recipients masked. It lets an operator or a model verify what was authorised without relying on a model's account of its own actions. Spending is now counted whenever a payment is authorised, even when the budget is opted out.
- **Honesty fixes in the documentation:** the README no longer calls the server "NSA MCP Guidance Compliant" (the NSA sheet is guidance, not a certifiable standard; the section is now a self-assessment, and a row that wrongly said no raw exception propagates is corrected); it no longer claims to "exceed" a third-party accuracy benchmark that was never measured; and the Swahili statistic that was misattributed to arXiv:2509.04516 is replaced by what that paper found. `SECURITY.md` now holds the required reporting block (it pointed to a different address and ranked models by resistance to poisoned tool calls, which this repository cannot support).
- Tests: 18 new (83 in all).

## 0.4.5
- **Security hardening:** a session budget bounds the TOTAL a server process may authorise in live mode (`MPESA_SESSION_BUDGET_KES`, default **300,000** KES; `0` or `none` = no budget, an explicit opt-out). Until now the 100,000 KES per-transaction cap bounded one payment but not the sum, so an agent could repeat a capped payment without limit. All eight money-out tools are covered through the single guard. It is counted when a payment is authorised and is not refunded on failure; a refusal is audited as `BLOCKED_OVER_SESSION_BUDGET` and tells the model not to retry. The sandbox is unaffected.
- **Behaviour change:** if you legitimately move more than 300,000 KES in one server session in live mode, set `MPESA_SESSION_BUDGET_KES` higher (or `0`).
- **Docs:** the README now says that `confirm_send` is supplied by the model, so the independent check is the MCP client's approval prompt, and recommends bounding the loss in the payment rail too (a dedicated low-balance shortcode, initiator limits).
- Tests: 9 new; the process-wide counter is reset around every test (`tests/conftest.py`), and one existing test that sends a very large amount now opts out of the budget explicitly. A test that could not fail was caught in review and replaced.

## 0.4.4
- **Fixed (audit):** every tool that logs `INITIATED` now also logs how the call ended, so the trail can be reconciled: `ACCEPTED`, `REJECTED:<code or status>`, `SENT:<n>/FAILED:<m>` (SMS), `RETURNED`, or `FAILED:<ExceptionType>` (the exception still propagates; only its type is logged, never its message). Refusals by the guard are still audited once as `BLOCKED_*`. A terminal line is written only if `INITIATED` was logged during that call.
- **Fixed (audit gap):** `sms_send` and `airtime_send` logged nothing when they succeeded; they now log `INITIATED` and a terminal line. SMS logs the number of recipients, never the numbers.
- **Fixed:** a missing credential now says which one (`MPESA_SHORTCODE is not set. Set it in the server's environment (see the README, Configuration).`) instead of a bare `KeyError: 'MPESA_SHORTCODE'`; 22 of the 23 tools used to fail that way without credentials.
- **Fixed:** the server reports its own version in the MCP handshake (it reported the FastMCP library version, 4.1.3).
- **Publishing:** the PyPI action is pinned to a commit, `mcp-publisher` is pinned to v1.8.1 with its SHA-256 verified, and the registry step is skipped when the version is already published, so a retry is harmless.
- Tests: 17 new (terminal outcomes, no numbers in the log, a blocked live-mode call never reaches the network, unchanged tool schema, every audited tool decorated, version agreement across pyproject, server.json, glama.json and the running server).

## 0.4.1
- Descriptions on PyPI, the registry and the MCP server card no longer claim the server was "tested with" a model; the README's Models section states that no model is recommended or certified.

## 0.4.0
- **Changed (live mode):** `sms_send` now needs `confirm_send=true` and refuses more than `MPESA_MAX_SMS_RECIPIENTS` recipients (default 50; 0 = no cap), like the money-moving tools. The sandbox is unrestricted.
- **Changed:** `get_model_hint()` returns neutral guidance; the unsourced benchmark scores and expired prices are gone.
- Real descriptions for all 23 tools, saying which move money or message people.

## v0.2.1 — 2026-07-01
- **Added** `get_model_hint()` tool (tool #23) — recommends `claude-sonnet-5` to
  Claude Desktop and Glama users connecting this server
- **Updated** README with Tested With section (Sonnet 5 + Opus 4.8)
- **Added** SECURITY.md — MCPTox 2026 threat model, OWASP MCP Top 10, mcp-scan guidance
- **Added** `.well-known/mcp-server-card.json` — MCP 2026 Server Card standard
- **Added** `DPGA_DATA_STATEMENT.md` — architecture statement for GID0093741 review

## v0.2.0 — 2026-06-15
- M-PESA Ratiba (standing orders) tools
- Bill Manager tools (opt-in, invoice, cancel)
- SIM swap and IMSI query tools
- STK Push, B2C, B2B, Dynamic QR, Tax Remittance
- Africa's Talking SMS + Airtime tools (sms_send, airtime_send)

## v0.1.x — 2025
- Initial Daraja API MCP implementation
- Core STK Push, account balance, transaction status
- PyPI publish via OIDC Trusted Publisher
