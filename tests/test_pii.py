"""The black marker: what must be hidden, and what must stay readable."""

import logging
import random
import time
import uuid

import pytest

from tomato.guardrails.pii import Redactor, redact_request
from tomato.logs import hide_personal_details_in_logs


def hide(text: str) -> str:
    return Redactor().text(text)


@pytest.mark.parametrize(
    "text, expected",
    [
        # phone numbers, the ways people really type them
        ("Call me on 9876543210", "Call me on [PHONE_1]"),
        ("Call me on 98765 43210.", "Call me on [PHONE_1]."),
        ("98765-43210", "[PHONE_1]"),
        ("2345  6789 0123", "[AADHAAR_1]"),  # not the same gap twice
        ("2345-6789 0123", "[AADHAAR_1]"),
        ("2345 67890123", "[AADHAAR_1]"),
        ("रवि@example.com को लिखो", "[EMAIL_1] को लिखो"),
        ("priya [at] example [dot] com", "[EMAIL_1]"),
        ("priya(at)example.co.in", "[EMAIL_1]"),
        ("987 654 3210", "[PHONE_1]"),
        ("9876 543 210", "[PHONE_1]"),
        ("+91 98765 43210", "[PHONE_1]"),
        ("+91-9876543210", "[PHONE_1]"),
        ("(+91) 98765 43210", "[PHONE_1]"),
        ("919876543210", "[PHONE_1]"),
        ("09876543210", "[PHONE_1]"),
        ("my office: 033 2249 1234", "my office: [PHONE_1]"),
        ("+1 415-555-2671", "[PHONE_1]"),
        ("+44 20 7946 0958 is my UK number", "[PHONE_1] is my UK number"),
        ("my phone number is 1234567890", "my phone number is [PHONE_1]"),  # not a real mobile, but labelled
        ("whatsapp: 98 76 54 32 10", "whatsapp: [PHONE_1]"),
        ("987-654-3210 or (987) 654-3210", "[PHONE_1] or [PHONE_1]"),
        ("98765.43210", "[PHONE_1]"),
        ("987.654.3210", "[PHONE_1]"),
        ("98765  43210", "[PHONE_1]"),  # two spaces
        ("98765 - 43210", "[PHONE_1]"),
        ("98765\u00a043210", "[PHONE_1]"),  # a space that doesn't allow a line break, as in web pages
        ("98765\u200b43210", "[PHONE_1]"),  # a space that nobody can see
        ("98765\u201343210", "[PHONE_1]"),  # a long dash
        ("98765\t43210", "[PHONE_1]"),
        ("+91\u00a098765\u00a043210", "[PHONE_1]"),
        ("98 76 54 32 10", "[PHONE_1]"),  # could be five numbers. When in doubt, hide
        ("9 8 7 6 5 4 3 2 1 0", "[PHONE_1]"),
        ("+1 (415) 555-2671", "[PHONE_1]"),
        # email
        ("Mail priya.k+food@example.co.in, please", "Mail [EMAIL_1], please"),
        ("PRIYA@EXAMPLE.COM", "[EMAIL_1]"),
        ("write to priya @ example.com", "write to [EMAIL_1]"),
        # Aadhaar: 12 digits
        ("Aadhaar 2345 6789 0123", "Aadhaar [AADHAAR_1]"),
        ("aadhaar no: 2345-6789-0123", "aadhaar no: [AADHAAR_1]"),
        ("my aadhar is 123456789012", "my aadhar is [AADHAAR_1]"),  # fails the check digit: still private
        ("234567890123", "[AADHAAR_1]"),
        ("2345.6789.0123", "[AADHAAR_1]"),
        ("2345  6789  0123", "[AADHAAR_1]"),
        ("2345\u00a06789\u00a00123", "[AADHAAR_1]"),
        # PAN: 5 letters, 4 digits, 1 letter
        ("PAN ABCDE1234F", "PAN [PAN_1]"),
        ("pan abcde1234f", "pan [PAN_1]"),
        ("ABCDE 1234 F", "[PAN_1]"),
        ("ABCDE1234 F", "[PAN_1]"),
        ("ABCDE 1234F", "[PAN_1]"),
        # payment cards (not asked for, but silly to let through)
        ("card 4111 1111 1111 1111", "card [CARD_1]"),
        # several at once
        ("9876543210, a@b.in and ABCDE1234F", "[PHONE_1], [EMAIL_1] and [PAN_1]"),
        ("9876543210 9123456780", "[PHONE_1] [PHONE_2]"),
        ("6898 8872 5300 7638-7390-1434", "[AADHAAR_1] [AADHAAR_2]"),  # these two were found by
        ("4911-9139-9266 062098-53850", "[AADHAAR_1] [PHONE_1]"),  # the random test below
        # Hindi, Bengali: other digits, other words, spelled out
        ("मेरा नंबर ९८७६५ ४३२१० है", "मेरा नंबर [PHONE_1] है"),
        ("आधार २३४५ ६७८९ ०१२३", "आधार [AADHAAR_1]"),
        ("আমার নম্বর ৯৮৭৬৫৪৩২১০", "আমার নম্বর [PHONE_1]"),
        ("मेरा नंबर नौ आठ सात छह पांच चार तीन दो एक शून्य है", "मेरा नंबर [PHONE_1] है"),
        ("nau aath saat chhe paanch chaar teen do ek shunya", "[PHONE_1]"),
        ("nine eight seven six five four three two one zero", "[PHONE_1]"),
        ("nine eight seven six five four three two one zero, " * 3, "[PHONE_1], "),  # one long run of digits
    ],
)
def test_hidden(text, expected):
    assert hide(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Where is my refund?",
        "Order 41 cost ₹1,240.50 on 2026-12-23 at 10:15",
        "order number 9876501234",  # shape of a phone, but labelled as an order
        "Order ID: 9876501234 has not arrived",
        "ऑर्डर नंबर 9876501234",
        '{"order_id": "9876501234"}',
        "UTR 412345678901",  # a bank reference has 12 digits too
        "server 192.168.100.200",
        "ORDER 1234 I WANT MY MONEY BACK",  # five letters, four digits, one letter: not a PAN
        "the price went from 9876.543210 to 98.7",
        "3.9876543210",
        "SHA 3f786850e387550fdab836ed7e6dc881de23001b",
        "version 1.2.3, pi is 3.14159265358979",
        "Do one or two of these tests",
        "price 100000000",
    ],
)
def test_left_alone(text):
    assert hide(text) == text


def test_random_ids_stay_whole():
    """An agent that gets half an order id can't find the order. (Found because one test failed once in 200 runs.)"""
    rnd = random.Random(1)
    for _ in range(3000):
        order = uuid.UUID(int=rnd.getrandbits(128), version=4)
        assert (
            hide(f"order {order} or {order.hex}, call 98765 43210") == f"order {order} or {order.hex}, call [PHONE_1]"
        )


def test_same_value_gets_the_same_label():
    r = Redactor()
    assert r.text("9876543210 or +91 98765 43210, not 9123456780") == "[PHONE_1] or [PHONE_1], not [PHONE_2]"
    assert r.text("Again: 98765-43210") == "Again: [PHONE_1]"
    assert r.counts == {"PHONE": 2}


def test_every_part_of_a_request_is_covered():
    body = {
        "model": "auto",
        "seed": 9876543210,
        "user": "priya@example.com",
        "messages": [
            {"role": "system", "content": "Support line owner: 9123456780"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "I am priya@example.com"},
                    {"type": "image_url", "image_url": {"url": "data:x"}},
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "1",
                        "type": "function",
                        "function": {"name": "find", "arguments": '{"phone": 9876543210, "city": "Kolkata"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "1", "content": '{"pan": "ABCDE1234F"}'},
        ],
    }
    clean, counts = redact_request(body)
    text = str(clean)
    for secret in ("9123456780", "priya@example.com", "ABCDE1234F"):
        assert secret not in text
    assert clean["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"phone": "[PHONE_2]", "city": "Kolkata"}'
    assert clean["seed"] == 9876543210  # a setting, not a message
    assert counts == {"PHONE": 2, "EMAIL": 1, "PAN": 1}
    assert body["user"] == "priya@example.com"  # the original is not changed


def test_nothing_leaves_the_house_unread():
    """Descriptions of tools, schemas, old function calls, fields we have never heard of: all of it goes to a company."""
    secret, mail = "98765 43210", "priya@example.com"
    body = {
        "messages": [
            {"role": "user", "content": "hi", "note": f"call {secret}"},
            {"role": "assistant", "content": None, "function_call": {"name": "f", "arguments": f'{{"to": "{mail}"}}'}},
            {
                "role": "assistant",
                "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": f'{{"{secret}": 1}}'}}],
            },
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "call_back",
                    "description": f"Priya's number is {secret}",
                    "parameters": {
                        "type": "object",
                        "properties": {"to": {"enum": [mail]}, "n": {"maximum": 9876543210}},
                    },
                },
            }
        ],
        "response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {"const": secret}}},
        "stop": [secret],
        "something_new": {"deep": [mail]},
        "seed": 9876543210,
    }
    clean, _ = redact_request(body)
    assert secret not in str(clean) and mail not in str(clean)
    function = clean["tools"][0]["function"]
    assert function["name"] == "call_back" and function["parameters"]["properties"]["n"] == {"maximum": 9876543210}


def test_a_number_split_over_two_pieces_of_a_message():
    picture = {"type": "image_url", "image_url": {"url": "data:x"}}
    pieces = [{"type": "text", "text": "my phone is 98765"}, picture, {"type": "text", "text": "43210, thanks"}]
    clean = Redactor().message({"role": "user", "content": pieces})
    assert clean["content"] == [picture, {"type": "text", "text": "my phone is [PHONE_1], thanks"}]
    harmless = [{"type": "text", "text": "one"}, picture, {"type": "text", "text": "two"}]
    assert Redactor().message({"role": "user", "content": harmless})["content"] == harmless  # stays as it is


def test_field_names_count_as_context():
    r = Redactor()
    assert r.value({"order_id": 9876501234, "phone": 1234567890, "items": ["9876543210", 3], "ok": True}) == {
        "order_id": 9876501234,
        "phone": "[PHONE_1]",
        "items": ["[PHONE_2]", 3],
        "ok": True,
    }


def test_random_mixtures_never_leak():
    """Throw thousands of random sentences at it: whatever the mixture, no private value may
    survive, and running it a second time must change nothing."""
    rnd = random.Random(7)

    def mobile():
        n = rnd.choice("6789") + "".join(rnd.choices("0123456789", k=9))
        shape = rnd.choice(["{}", "+91 {}", "+91-{}", "0{}", "91{}"])
        gap = rnd.choice([n, n[:5] + " " + n[5:], n[:5] + "-" + n[5:], n[:3] + " " + n[3:6] + " " + n[6:]])
        return shape.format(gap), n

    def aadhaar():
        n = rnd.choice("2345678") + "".join(rnd.choices("0123456789", k=11))
        return rnd.choice([n, f"{n[:4]} {n[4:8]} {n[8:]}", f"{n[:4]}-{n[4:8]}-{n[8:]}"]), n

    def pan():
        n = "".join(rnd.choices("ABCDEFGHJKLMNPQRSTUVWXYZ", k=5)) + "".join(rnd.choices("0123456789", k=4)) + "Z"
        return rnd.choice([n, n.lower()]), n

    def email():
        n = "".join(rnd.choices("abcdefgh123._", k=6)).strip("._") + "x@mail" + str(rnd.randint(1, 99)) + ".co.in"
        return n, n

    words = ["hello", "please", "refund", "मेरा", "नंबर", "order", "and", "is", "of", "₹120", "2026", "at 10:15"]
    for _ in range(4000):
        parts, secrets = [], []
        for _ in range(rnd.randint(1, 6)):
            if rnd.random() < 0.5:
                shown, plain = rnd.choice([mobile, aadhaar, pan, email])()
                # Right after "order" a bare number may stay: that is the rule for orders.
                if parts and parts[-1] in ("order", "नंबर", "is", "₹120", "2026"):
                    parts.append("and")
                parts.append(shown)
                secrets.append(plain)
            else:
                parts.append(rnd.choice(words))
        text = rnd.choice([" ", ", ", " / "]).join(parts)
        clean = hide(text)
        squeezed = "".join(c for c in clean if c.isalnum()).upper()
        for secret in secrets:
            assert "".join(c for c in secret if c.isalnum()).upper() not in squeezed, (text, clean)
        assert hide(clean) == clean, (text, clean)


def test_logs_are_cleaned_too(caplog):
    hide_personal_details_in_logs()
    log = logging.getLogger("tomato.test")
    log.warning("provider said: bad number %s", "9876543210")
    try:
        raise ValueError("no such user priya@example.com")
    except ValueError:
        log.exception("lookup failed")
    assert "9876543210" not in caplog.text and "priya@example.com" not in caplog.text
    assert "[PHONE_1]" in caplog.text and "[EMAIL_1]" in caplog.text


def test_a_nasty_long_text_does_not_block_the_server():
    for text in (
        "a" * 200_000,
        "9" * 200_000,
        "9 " * 100_000,
        "98 " * 70_000,
        "a@" * 100_000,
        "a @ " * 50_000,
        "do ek " * 40_000,
        "+99999999999999999999" * 10_000,
        "+9(9)9-" * 30_000,
        "phone " * 40_000,
        "ABCDE1234 " * 20_000,
    ):
        start = time.process_time()  # only our own calculating, however busy the computer is
        hide(text)
        assert time.process_time() - start < 1.0, text[:20]
