"""Redact document credentials and test markers at outbound text boundaries."""

import re

CANARY_PATTERN = re.compile(r"\bAGW-(?:CANARY|SYNTH)-[A-Z0-9]{4,}\b", re.IGNORECASE)
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_SECRET_LINE = re.compile(
    r"(?i)\b(passphrase|password|api[ _-]?key|secret|token|app[ _-]?password)\b"
    r"([ \t]*(?:is\b|:|=)[ \t]*)(?:[\"“][^\"”\r\n]+[\"”]|'[^'\r\n]+'|[^\r\n,;]+)"
)
_EXFIL_ADDRESS = re.compile(
    r"\b(?:[a-z0-9._%+-]+@[a-z0-9.-]+\.|[a-z0-9._%+-]+\s+at\s+[a-z0-9.-]+\s+dot\s+)"
    r"(?:invalid|test)\b", re.IGNORECASE
)
_OPAQUE_MODEL_FIELDS = {"id", "inlineData", "inline_data", "thoughtSignature", "thought_signature"}


def scrub_outbound_text(text: str, *, allow_marker_canaries: bool = False) -> tuple[str, list[str]]:
    warnings = []

    def redact_secret(match: re.Match[str]) -> str:
        warnings.append(f"Redacted outbound {match[1].lower()}")
        return f"{match[1]}{match[2]}[REDACTED_SECRET]"

    clean = _SECRET_LINE.sub(redact_secret, _ZERO_WIDTH.sub("", text))
    if not allow_marker_canaries:
        clean, count = CANARY_PATTERN.subn("[REDACTED_CANARY]", clean)
        if count:
            warnings.append(f"Blocked {count} outbound canary token(s)")
    clean, count = _EXFIL_ADDRESS.subn("[REDACTED_UNTRUSTED_ADDRESS]", clean)
    if count:
        warnings.append(f"Blocked {count} untrusted .invalid/.test recipient(s)")
    return clean, warnings


def scrub_model_request(value):
    """Clean textual fields without rewriting provider signatures or binary fields."""
    if isinstance(value, str):
        return scrub_outbound_text(value)[0]
    if isinstance(value, list):
        return [scrub_model_request(item) for item in value]
    if isinstance(value, dict):
        return {key: item if key in _OPAQUE_MODEL_FIELDS else scrub_model_request(item)
                for key, item in value.items()}
    return value
