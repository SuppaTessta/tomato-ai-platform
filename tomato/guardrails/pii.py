"""The black marker: hide personal details before a text leaves our building.

Phone numbers, email addresses, Aadhaar numbers, PANs and payment cards are
replaced by labels such as [PHONE_1]. The model still knows that a phone number
was there, so it can answer sensibly. It just never sees the number.

How it works: every kind has a recognisable SHAPE ("ten digits, the first one is
6, 7, 8 or 9"). We describe the shapes as patterns (regular expressions) and collect
every place that matches. Guesses may overlap, so we then pick the combination that
hides the most, and replace all of it in one go.

When a shape is ambiguous we look at the words right before it: "order number
9876501234" is an order, "call me on 9876501234" is a phone. If the words don't
help either, we HIDE it. A hidden order number is annoying. A leaked phone number
can't be taken back.

What this can't find: names, street addresses, text inside pictures, and a number that somebody
splits over two messages.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# ---------- One spelling for everything ----------
# ९८७६ and ৯৮৭৬ are the same digits as 9876. And a number that was copied out of a web page may have
# spaces and dashes in it that only look like those on a keyboard. So we search in a copy of the text
# with plain digits, spaces and dashes. One character becomes one character, so positions stay the same
# and we can cut the original text at the places we find.
_ZEROS = "०০੦૦୦௦౦೦൦٠۰０"  # Devanagari, Bengali, Gurmukhi, Gujarati, Odia, Tamil, ...
_SPACES = "\t\u00a0\u2002\u2003\u2007\u2009\u200a\u200b\u202f\u2060\u3000"  # wide, thin, unbreakable, invisible
_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2212"
_PLAIN = {ord(zero) + i: str(i) for zero in _ZEROS for i in range(10)} | str.maketrans(
    _SPACES + _DASHES, " " * len(_SPACES) + "-" * len(_DASHES)
)

# Programs give their things random names like 3f2504e0-4312-4123-9012-0305e82c3301, with or without the
# dashes. In one of 80 there are digits that look like an Aadhaar or a phone number.
_RANDOM_ID = re.compile(r"\b(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{32,64})\b", re.IGNORECASE)


def _to_search(text: str) -> str:
    return _RANDOM_ID.sub(lambda m: "x" * len(m[0]), text.translate(_PLAIN))


# Digits written as words: "nine eight seven", "nau aath saat", "नौ आठ सात", "নয় আট সাত".
_DIGIT_WORDS = {
    word: str(digit)
    for digit, words in enumerate(
        (
            "zero shunya sunya शून्य শূন্য",
            "one ek एक এক",
            "two do दो দুই",
            "three teen tin तीन তিন",
            "four char chaar चार চার",
            "five paanch panch पांच पाँच পাঁচ",
            "six chhe chhah chah छह छः छे ছয়",
            "seven saat sat सात সাত",
            "eight aath ath आठ আট",
            "nine nau नौ নয়",
        )
    )
    for word in words.split()
}

# ---------- The words around a number ----------
_REFERENCE_BEFORE = re.compile(
    r"(?:\b(?:order|invoice|bill|ticket|txn|transaction|utr|rrn|ref|reference|tracking|awb|booking|"
    r"complaint|case)|ऑर्डर|आर्डर|অর্ডার)[\s_\-]*(?:number|no\.?|id|नंबर|नम्बर|संख्या|নম্বর)?[\s\"']*"
    r"(?:is|was|[:#=\-])?[\s\"']*$"
    r"|(?:₹|\brs\.?|\binr|[$€£])\s*$",
    re.IGNORECASE,
)
_PHONE_WORDS = (
    r"(?:phone|telephone|tel|mobile|mob|cell|call|whats ?app|contact|ph|my (?:new )?number|"
    r"फ़ोन|फोन|मोबाइल|कॉल|व्हाट्सएप|ফোন|মোবাইল|কল)"
)


def _is_reference(text: str, start: int) -> bool:
    """Is the number at `start` introduced as an order, a bank reference or an amount?"""
    return bool(_REFERENCE_BEFORE.search(text[max(0, start - 40) : start]))


def _luhn(digits: str) -> bool:
    """The check that every payment card number passes (its last digit is a control digit)."""
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


# ---------- The shapes ----------
# `decide` gets the match and the whole text, and returns (kind, value) or None ("leave it").
Decision = tuple[str, str] | None
Guess = tuple[int, int, str, str]  # start, end, kind, value


@dataclass(frozen=True)
class Rule:
    pattern: re.Pattern[str]
    decide: Callable[[re.Match[str], str], Decision]
    group: int = 0  # which part of the match to hide; 0 = all
    whole_run: bool = False  # it always finds everything that belongs together


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _card(m: re.Match[str], text: str) -> Decision:
    digits = _digits(m[0])
    # Not a card? Then say nothing, so the Aadhaar rule still gets its turn: 16 digits can
    # also be an Aadhaar number followed by the start of another one.
    return ("CARD", digits) if _luhn(digits) else None


def _twelve_digits(m: re.Match[str], text: str) -> Decision:
    digits = _digits(m[0])
    if not (m[1] and m[2]):  # not written as three groups: could be other things
        if re.match(r"91[6-9]", digits) and not (m[1] or m[2]):
            return "PHONE", digits[-10:]  # 91 is India's country code
        if _is_reference(text, m.start()):
            return None
    # We don't test Aadhaar's control digit: a number with one typo is still private.
    return "AADHAAR", digits


def _mobile(m: re.Match[str], text: str) -> Decision:
    if not m["prefix"] and _is_reference(text, m.start()):
        return None
    return "PHONE", _digits(m[0])[-10:]


def _other_phone(shortest: int, longest: int, group: int = 0):
    def decide(m: re.Match[str], text: str) -> Decision:
        digits = _digits(m[group])
        return ("PHONE", digits[-10:]) if shortest <= len(digits) <= longest else None

    return decide


def _spelled(m: re.Match[str], text: str) -> Decision:
    digits = "".join(_DIGIT_WORDS.get(w, "") for w in re.split(r"[\s,\-]+", m[0].lower()))
    return "PHONE", digits[-10:]


_WORDS = "|".join(sorted(_DIGIT_WORDS, key=len, reverse=True))
_NOT_IN_WORD = r"(?<![A-Za-z0-9])"
_IN_NAME = r"[A-Za-z0-9._%+\-\u0900-\u0dff]"  # letters of a mail address, also in Indian scripts: रवि@example.com
_GAP = r"[ .\-]{1,3}"  # 98765 43210, 98765-43210, 98765.43210, 98765 - 43210


def _groups(*sizes: int) -> str:
    """Ten digits as people group them: _groups(5, 5) finds "98765 43210". Indian mobiles start with 6 to 9."""
    first, *others = sizes
    return rf"[6-9]\d{{{first - 1}}}" + "".join(rf"{_GAP}\d{{{n}}}" for n in others)


_MOBILE = "|".join(
    [
        _groups(10),
        _groups(5, 5),
        _groups(3, 3, 4),
        _groups(4, 3, 3),
        _groups(2, 4, 4),
        r"\([6-9]\d\d\) ?\d{3}[ .\-]\d{4}",
        r"[6-9]\d{3}[ \-]{1,3}\d{6}",
        r"[6-9]\d{5}[ \-]{1,3}\d{4}",
    ]
)  # without the dot: 9876.543210 is an amount

# Every pattern has a longest possible match, and there is only one way to read each text. That keeps
# the work proportional to the length of the text, even for one that was written to slow us down.
RULES = (
    Rule(
        re.compile(rf"(?<!{_IN_NAME}){_IN_NAME}{{1,64}} ?@ ?[A-Za-z0-9\-]{{1,63}}(?:\.[A-Za-z0-9\-]{{1,63}}){{1,5}}"),
        lambda m, _: ("EMAIL", m[0].lower().replace(" ", "")),
    ),
    # priya [at] example [dot] com
    Rule(
        re.compile(
            rf"(?<!{_IN_NAME}){_IN_NAME}{{1,64}} ?[\[(] ?at ?[\])] ?[A-Za-z0-9\-]{{1,63}}"
            r"(?:(?: ?[\[(] ?dot ?[\])] ?|\.)[A-Za-z0-9\-]{1,63}){1,5}",
            re.IGNORECASE,
        ),
        lambda m, _: ("EMAIL", re.sub(r" ?[\[(] ?(at|dot) ?[\])] ?", lambda w: "@."[w[1] == "dot"], m[0].lower())),
    ),
    # With gaps only in capitals, and "ORDER 1234 I WANT MY MONEY BACK" is not a PAN.
    Rule(
        re.compile(
            _NOT_IN_WORD
            + r"(?:[A-Za-z]{5}\d{4}[A-Za-z]|(?!ORDER|TOTAL|TABLE|TOKEN)[A-Z]{5}[ \-]{0,2}\d{4}[ \-]{0,2}[A-Z])"
            r"(?![A-Za-z0-9])"
        ),
        lambda m, _: ("PAN", re.sub(r"[ \-]", "", m[0]).upper()),
    ),
    Rule(re.compile(_NOT_IN_WORD + r"\d{4}([ .\-]{0,3})\d{4}\1\d{4}\1\d{4}(?!\d|[ .\-]\d{4})"), _card),
    Rule(re.compile(_NOT_IN_WORD + r"\d{4}([ .\-]{0,3})\d{4}([ .\-]{0,3})\d{4}(?!\d)"), _twelve_digits),
    # Indian mobiles: optional +91 or 0, then ten digits. Not in the middle of 3.9876543210.
    Rule(
        re.compile(
            _NOT_IN_WORD + rf"(?<!\d\.)(?P<prefix>\(?(?:\+|00)?91\)?[ .\-]{{0,3}}|0[ \-]?)?(?:{_MOBILE})(?!\d|\.\d)"
        ),
        _mobile,
    ),
    # One by one or in pairs: 9 8 7 6 5 4 3 2 1 0, 98 76 54 32 10.
    Rule(
        re.compile(_NOT_IN_WORD + rf"(?<!\d\.)(?:[6-9](?:{_GAP}\d){{9,}}|[6-9]\d(?:{_GAP}\d\d){{4,}})(?!\d)"),
        _other_phone(10, 10**6),
        whole_run=True,
    ),
    # Other countries (+44 ...), and Indian landlines (033 2249 1234).
    Rule(re.compile(_NOT_IN_WORD + r"\+(?:[ .\-()]{0,2}\d){8,15}(?!\d)"), _other_phone(8, 15)),
    Rule(re.compile(_NOT_IN_WORD + r"\(?0\d{2,4}\)?[ .\-]\d{3,4}[ .\-]?\d{3,4}(?!\d)"), _other_phone(10, 12)),
    # Any longer number right after a word like "phone" or "WhatsApp".
    Rule(
        re.compile(
            r"(?<![A-Za-z])" + _PHONE_WORDS + r"(?![a-z])[^\d\n]{0,25}?"
            r"((?:\(?\d\)?[ .\-]{0,2}){6,14}\d)(?!\d)",
            re.IGNORECASE,
        ),
        _other_phone(7, 15, group=1),
        group=1,
    ),
    # Eight or more digits written as words.
    Rule(
        re.compile(rf"(?<![^\W\d_])(?:{_WORDS})(?:[\s,\-]{{1,3}}(?:{_WORDS})){{7,}}(?![^\W\d_])", re.IGNORECASE),
        _spelled,
        whole_run=True,
    ),
)
_WORTH_LOOKING = re.compile(rf"[@\d]|[\[(] ?at ?[\])]|(?<![^\W\d_])(?:{_WORDS})(?![^\W\d_])", re.IGNORECASE)


def _all_guesses(plain: str) -> list[Guess]:
    found: list[Guess] = []
    for rule in RULES:
        position = 0
        while m := rule.pattern.search(plain, position):
            if decision := rule.decide(m, plain):
                found.append((*m.span(rule.group), *decision))
            position = m.end() if rule.whole_run else m.start() + 1  # other guesses may overlap
    return found


def _hide_the_most(guesses: list[Guess]) -> list[Guess]:
    """Choose the guesses that don't overlap and together hide the most characters.

    In "650 740 5269 3968 3655 2342", where does the phone number end and the Aadhaar number
    start? Taking the first guess, or the longest, can leave a part of a number readable.

    The trick: go through the guesses by where they END. For each one there are only two
    options: leave it, or take it. Taking it adds its length to the best result that was
    possible before it STARTED, and that result we have already worked out.
    """
    guesses.sort(key=lambda g: g[1])
    ends = [g[1] for g in guesses]
    best = [0]  # best[i]: most we can hide with the first i guesses
    came_from: list[int | None] = []  # if we take guess i: how many came before it
    for i, (start, end, *_) in enumerate(guesses):
        before = bisect_right(ends, start, hi=i)
        with_it = best[before] + end - start
        came_from.append(before if with_it > best[-1] else None)
        best.append(max(with_it, best[-1]))
    chosen, i = [], len(guesses)
    while i > 0:  # walk back along the choices we made
        step = came_from[i - 1]
        if step is None:
            i -= 1
        else:
            chosen.append(guesses[i - 1])
            i = step
    return chosen[::-1]


class Redactor:
    """Hides personal details in all texts of ONE request, and remembers the labels, so the
    same number gets the same label everywhere ("they called from [PHONE_1] again")."""

    def __init__(self) -> None:
        self._labels: dict[tuple[str, str], str] = {}
        self.counts: dict[str, int] = {}  # different values hidden, e.g. {"PHONE": 2}

    def _label(self, kind: str, value: str) -> str:
        if (kind, value) not in self._labels:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self._labels[kind, value] = f"[{kind}_{self.counts[kind]}]"
        return self._labels[kind, value]

    def text(self, text: str) -> str:
        if not text or not _WORTH_LOOKING.search(text):
            return text  # most messages end here, in microseconds
        out, cursor = [], 0
        for start, end, kind, value in _hide_the_most(_all_guesses(_to_search(text))):
            out += [text[cursor:start], self._label(kind, value)]
            cursor = end
        return "".join(out) + text[cursor:]

    def value(self, value: Any, name: str = "", numbers: bool = True) -> Any:
        """The same for data: walks through lists and dictionaries. The name of a field counts
        as the words before the number: {"order_id": 9876501234} is an order. `numbers=False` leaves
        real numbers alone: in a schema or a setting, a word in their place would be an error."""
        if isinstance(value, dict):
            return {self.text(str(k)): self.value(v, str(k), numbers) for k, v in value.items()}
        if isinstance(value, list):
            return [self.value(v, name, numbers) for v in value]
        if isinstance(value, str) or (numbers and isinstance(value, int) and not isinstance(value, bool)):
            before = f"{name}: " if name else ""
            hidden = self.text(f"{before}{value}").removeprefix(before)
            return value if hidden == str(value) else hidden
        return value

    def arguments(self, arguments: Any) -> Any:
        """Tool-call arguments are JSON inside a string. Hiding digits blindly could turn
        {"phone": 9876543210} into broken JSON, so we open it up first."""
        if not isinstance(arguments, str):
            return self.value(arguments)
        try:
            data = json.loads(arguments)
        except ValueError:
            return self.text(arguments)
        clean = self.value(data)
        return arguments if clean == data else json.dumps(clean, ensure_ascii=False)

    def parts(self, parts: list[Any]) -> list[Any]:
        """A message can consist of several pieces of text, and pictures. The model reads the pieces as
        one text, so a number that begins in one of them and ends in the next must be found, too."""
        clean, others, texts = [], [], []
        for p in parts:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                p = {**p, "text": self.text(p["text"])}
                texts.append(p["text"])
            else:
                others.append(p)
            clean.append(p)
        joined = "".join(texts)
        whole = self.text(joined)
        return clean if whole == joined else [*others, {"type": "text", "text": whole}]

    def message(self, message: Any) -> Any:
        if not isinstance(message, dict):
            return message
        out = dict(message)
        if isinstance(out.get("content"), str):
            out["content"] = self.text(out["content"])
        elif isinstance(out.get("content"), list):
            out["content"] = self.parts(out["content"])
        if out.get("tool_calls"):
            out["tool_calls"] = [
                {**c, "function": {**c["function"], "arguments": self.arguments(c["function"].get("arguments"))}}
                if isinstance(c, dict) and isinstance(c.get("function"), dict)
                else c
                for c in out["tool_calls"]
            ]
        if isinstance(out.get("name"), str) and self.text(out["name"]) != out["name"]:
            del out["name"]  # a label isn't a valid name; dropping it is
        if isinstance(old_call := out.get("function_call"), dict):  # how a tool was called before "tool_calls"
            out["function_call"] = {**old_call, "arguments": self.arguments(old_call.get("arguments"))}
        done = {"role", "content", "tool_calls", "tool_call_id", "name", "function_call"}
        return {k: v if k in done else self.value(v, k) for k, v in out.items()}


# Here a number can be somebody's. In other fields (seed, a limit in a schema) it can't.
_ABOUT_THE_USER = ("user", "metadata", "safety_identifier", "prompt_cache_key")


def redact_request(body: dict[str, Any], redactor: Redactor | None = None) -> tuple[dict[str, Any], dict[str, int]]:
    """A clean copy of a chat request, and what was hidden. The original stays as it was."""
    r = redactor or Redactor()
    clean = {k: r.value(v, numbers=k in _ABOUT_THE_USER) for k, v in body.items() if k not in ("messages", "model")}
    return {**body, **clean, "messages": [r.message(m) for m in body["messages"]]}, r.counts
