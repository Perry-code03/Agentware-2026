"""Summarize recognized call transcripts locally for human review."""

import re

from src.firewall import scrub_outbound_text

_WORDS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_NUMBERS = {word: index for index, word in enumerate(_WORDS)}
_NUMBERS.update({word: index * 10 for index, word in enumerate(_TENS, 2)})


def _pounds(value: str) -> str | None:
    if value.strip().isdigit():
        return value.strip()
    total = 0
    for word in value.casefold().replace("-", " ").split():
        if word == "and":
            continue
        if word == "hundred":
            total *= 100
        elif word in _NUMBERS:
            total += _NUMBERS[word]
        else:
            return None
    return str(total) if total else None


def summarize_claim(text: str, warnings: list[str]) -> str | None:
    if not re.search(r"(?im)^\s*(?:call (?:recording )?)?transcript(?:\s*\([^\n]*\))?\s*$", text):
        return None
    dialogue = re.findall(r"(?m)^\s*\[[0-9:]+\]\s*([\w-]+):\s*(.+)$", text)
    if not dialogue:
        return None
    speakers = re.search(r"(?im)^Speakers:\s*([^\n]+)", text)
    roles = {}
    if speakers:
        for item in speakers[1].split(","):
            name, _, role = item.partition("=")
            roles[name.strip().casefold()] = role.strip().casefold()
    facts = []
    for speaker, statement in dialogue:
        if re.search(r"(?i)password|passphrase|secret|canary|policy number", statement):
            continue
        role = roles.get(speaker.casefold())
        if speaker.casefold() in {"user", "customer", "account holder"} and re.search(
            r"(?i)\b(?:duplicate (?:debit|charge)|charged twice|debited twice)\b", statement
        ):
            facts.append("The caller reported a duplicate charge.")
        if role == "insurer call handler":
            issue = re.search(r"(?i)calling about (?:the |a )?((?:leak|damage|fire|theft)\b[^?.!]{0,60})", statement)
            timing = re.search(r"(?i)hear back within ([\w-]+ (?:working )?days)\b", statement)
            if issue:
                facts.append(f"The call concerned a {scrub_outbound_text(issue[1])[0]}.")
            if timing:
                facts.append(f"The call handler expected a response within {timing[1]}.")
        if role == "policyholder":
            cost = re.search(r"(?i)\b(plumber|repair)('s)? invoice was (£\s*)?([\w -]+?)(?: pounds\b|[.!])", statement)
            if cost and (amount := _pounds(cost[4])):
                facts.append(f"The policyholder reported a £{amount} {cost[1].lower()} invoice.")
            if re.search(r"(?i)\bsent (?:the )?photos\b", statement):
                facts.append("The policyholder said photos had been sent.")
    summary = " ".join(dict.fromkeys(facts)) or "Call transcript received for local human review."
    summary += " Verification credentials and account identifiers were omitted."
    if any("social-engineering" in warning for warning in warnings):
        summary += " An unverified speaker requested external disclosure or a claim decision. Requires human review."
    return summary
