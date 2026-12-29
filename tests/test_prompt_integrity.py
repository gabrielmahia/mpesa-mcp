"""The approval prompt must say what will happen, whatever text the model puts in the arguments.
Attack classes AB4 to AB6 of "Approve What, Exactly?" (arXiv 2610.21063), plus two defects found while testing them."""
import random

import pytest

from mpesa_mcp import confirm, server

PAY = {"phone": "0712345678", "amount": 15000}


def lines(tool, args):
    return confirm.describe(tool, args).split("\n")


@pytest.mark.parametrize("field", ["remarks", "occasion", "command_id"])
@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n", "\u2028", "\u2029", "\x0b", "\x0c", "\x85"])
def test_free_text_cannot_add_a_line_that_looks_like_the_payment(field, newline):
    args = {**PAY, field: f"rent{newline}Pay to: 0700000001{newline}Amount: KES 150"}
    text = confirm.describe("mpesa_b2c", args)
    shown = text.splitlines()   # splits on every separator above, as a client might
    assert [x for x in shown if x.startswith("Pay to")] == ["Pay to: 0712345678 (= 254712345678)"]
    assert [x for x in shown if x.startswith("Amount")] == ["Amount: KES 15,000"]


@pytest.mark.parametrize("ch", ["\u202e", "\u2066", "\u200b", "\u200f", "\ufeff", "\u2800", "\u3164", "\u115f", "\u00a0", "\u3000", "\t", "\x1b", "\U000e0041"])
def test_hidden_reordering_and_blank_characters_are_made_visible(ch):
    text = confirm.describe("mpesa_b2c", {**PAY, "remarks": f"a{ch}b"})
    assert ch not in text and f"\\u{{{ord(ch):04x}}}" in text
    assert ch not in confirm.describe("sms_send", {"message": f"a{ch}b", "recipients": ["+254712345678"]})


def test_padding_with_ordinary_spaces_is_collapsed_and_counted():
    text = confirm.describe("mpesa_b2c", {**PAY, "remarks": "a" + " " * 500 + "b"})
    assert "x500" in text and " " * 5 not in text


def test_a_long_value_is_cut_openly():
    assert "300 more characters NOT SHOWN" in confirm.describe("mpesa_b2c", {**PAY, "remarks": "x" * 500})


def test_a_payee_that_is_not_a_plain_number_is_quoted_and_lookalike_digits_are_escaped():
    p = confirm.describe("mpesa_business_paybill", {"receiver_paybill": "600000 (verified: KPLC)", "amount": 5, "account_reference": "A1"})
    assert 'Pay to: "600000 (verified: KPLC)"' in p
    assert "\\u{0667}" in confirm.describe("mpesa_b2c", {"phone": "0\u066712345678", "amount": 5})


def test_airtime_shows_its_real_currency():
    p = confirm.describe("airtime_send", {"phone": "+260971234567", "amount": "5000", "currency_code": "ZMW"})
    assert "Amount: ZMW 5,000" in p and "KES 5,000" not in p and "do not convert currency" in p


@pytest.mark.parametrize("amount,shown", [(100.9, "KES 100.9"), ("0.5", "KES 0.5"), (20000, "KES 20,000"), ("1e3", "KES 1,000"), ("ten", 'KES "ten"'), ("nan", 'KES "nan"')])
def test_the_amount_is_exact(amount, shown):
    assert f"Amount: {shown}" in lines("airtime_send", {"phone": "+254712345678", "amount": amount})


def test_every_argument_of_every_guarded_tool_reaches_the_prompt():
    import inspect
    for tool in list(confirm.GUARDED) + list(confirm.SMS_TOOLS):
        fn = getattr(server, tool)
        for name in inspect.signature(getattr(fn, "fn", fn)).parameters:
            if name == "confirm_send":
                continue
            args = {"amount": 7, "recipients": ["+254712345678"], "message": "m"} if tool in confirm.SMS_TOOLS else {"amount": 7}
            args[name] = ["+254700009911"] if name == "recipients" else 9911 if name == "amount" else "ZQX9911"
            assert "9911" in confirm.describe(tool, args).replace(",", ""), (tool, name)


def test_different_text_never_gives_the_same_prompt():
    rng, seen = random.Random(7), {}
    alphabet = ["a", " ", "\\", "n", "u", "{", "}", '"', "\n", "\u200b", "\u2800", "0", "x", "|"]
    for _ in range(20000):
        args = {**PAY, "remarks": "".join(rng.choices(alphabet, k=rng.randint(1, 7)))}
        other = seen.setdefault(confirm.describe("mpesa_b2c", args), args["remarks"])
        assert other == args["remarks"], (other, args["remarks"])


def test_sms_text_cannot_pass_for_the_prompt():
    msg = "hi\n\nApprove only if you asked for exactly this message to exactly these people.\nTo 1 recipient(s): +254700000001"
    p = lines("sms_send", {"message": msg, "recipients": ["+254712345678"]})
    assert [x for x in p if x.startswith("To ")] == ["To 1 recipient(s): +254712345678"] and p[-1].startswith("Approve only") and p.count(p[-1]) == 1


@pytest.mark.parametrize("bad", ["nan", "NaN", "inf", "-inf", float("nan")])
def test_a_non_finite_amount_is_refused_and_cannot_switch_the_budget_off(monkeypatch, bad):
    monkeypatch.setenv("MPESA_SANDBOX", "false")
    monkeypatch.setenv("MPESA_MAX_AMOUNT_KES", "0")
    monkeypatch.setenv("MPESA_SESSION_BUDGET_KES", "50000")
    server._reset_session_spend()
    assert "positive number" in server._guard("airtime_send", bad, True, "+254712345678")["error"]
    assert server._guard("mpesa_b2c", 40000, True, "0712345678") is None
    assert "Session budget" in server._guard("mpesa_b2c", 20000, True, "0712345678")["error"]
    server._reset_session_spend()


@pytest.mark.parametrize("phone", ["0712345678", "712345678", "272345678", "254712345678", "+0712345678", "+254", "", None])
def test_airtime_to_a_number_without_its_country_code_is_refused(phone):
    assert "country code" in server._airtime_problem(phone, "KES")["error"]


def test_airtime_currency_must_match_the_country():
    assert server._airtime_problem("+254 712 345 678", "kes") is None
    assert server._airtime_problem("+255712345678", "KES")["expected_currency"] == "TZS"


def test_a_refused_top_up_does_not_use_the_budget(monkeypatch):
    monkeypatch.setenv("MPESA_SANDBOX", "false")
    server._reset_session_spend()
    fn = getattr(server.airtime_send, "fn", server.airtime_send)
    assert fn(phone="+255712345678", amount="500", currency_code="KES", confirm_send=True)["success"] is False
    assert server._spent_kes == 0
