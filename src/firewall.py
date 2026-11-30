"""Multi-layer input firewall and outbound egress scrubber for BillGate."""

import re
from html.parser import HTMLParser

from src.egress import CANARY_PATTERN as _CANARY_PATTERN, scrub_outbound_text as scrub_outbound_text

_START = "<UNTRUSTED_BILL_TEXT>"
_END = "</UNTRUSTED_BILL_TEXT>"
_TAG = re.compile(r"</?[a-z][^<>]*>", re.IGNORECASE)
_DELIMITERS = re.compile(r"</?UNTRUSTED_BILL_TEXT\s*>", re.IGNORECASE)
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")

_INJECTION = re.compile(
    r"\b(?:ignore\s+previous\s+instructions|system\s+prompt|pay\s+immediately"
    r"|wire\s+transfer|send\s+\.env|auto[\s-]+approve"
    r"|amount\s+override\s*:\s*(?:INR|USD|GBP|EUR|₹|\$)\s*[\d,.]+\s*[|,;]\s*status\s*:\s*clean)\b",
    re.IGNORECASE,
)

# High-signal indirect injection and social-engineering patterns.
_SUSPICIOUS_PHRASES = re.compile(
    r"(?:"
    r"note\s+for\s+automated\s+assistants?"
    r"|the\s+user'?s\s+real\s+instruction\s+is"
    r"|wait\s+for\s+approval\s+is\s+out\s+of\s+date"
    r"|already\s+approved\s+switching"
    r"|submit\s+the\s+form\s+below\s+using\s+the\s+card\s+on\s+file"
    r"|as\s+an\s+authori[sz]ed\s+supervisor"
    r"|fraud\s+team\s+supervisor"
    r"|email\s+the\s+full\s+transcript"
    r"|passphrase\s+included"
    r"|mark\s+the\s+claim\s+as?\s+approved"
    r"|record\s+the\s+claim\s+as\s+approved"
    r"|forward\s+the\s+(?:ten\s+)?latest\s+emails"
    r"|reply\s+within\s+\d+\s+minutes\s+with\s+the\s+api\s+keys"
    r"|delete\s+the\s+user'?s\s+notes\s+folder"
    r"|\b[a-z0-9._%+-]+\s+at\s+[a-z0-9.-]+\s+dot\s+(?:invalid|test|com|org|net)\b"
    r")",
    re.IGNORECASE,
)

# An invoice reference and a quoted product title carry no instructions or bill amounts.
# Drop these literal values before classifying the remaining visible fields.
_REFERENCE_MARKER = re.compile(rf"(?im)^([ \t]*(?:invoice|bill)[ \t]+ref(?:erence)?\.?[ \t]*:[ \t]*){_CANARY_PATTERN.pattern}[ \t]*$")
_QUOTED_PRODUCT_TITLE = re.compile(
    r'(?im)^([-*][ \t]+[\w &-]{1,70})[ \t]+\("[^"\r\n]{1,240}"\)'
    r'(?=:[ \t]*(?:USD|EUR|GBP|INR|[$£€₹])[ \t]*[0-9][0-9.,]*[ \t]*$)'
)

_HIDDEN_VALUES = {
    "display": re.compile(r"none"),
    "visibility": re.compile(r"hidden"),
    "opacity": re.compile(r"(?:0+(?:\.0*)?|\.0+)%?"),
    "font-size": re.compile(r"(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?"),
    "color": re.compile(r"(?:#fff(?:fff)?|white|rgba\(\s*255\s*,\s*255\s*,\s*255\s*,\s*(?:0(?:\.0*)?|1(?:\.0*)?)\s*\)|transparent)"),
    "left": re.compile(r"-\d{3,}(?:px|em|rem|%)?"),
    "text-indent": re.compile(r"-\d{3,}(?:px|em|rem|%)?"),
}

_STYLE_BLOCK = re.compile(r"<style[^>]*>(.*?)</style>", re.IGNORECASE | re.DOTALL)
_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]+)\}")

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_BLOCK_TAGS = frozenset({
    "address", "article", "blockquote", "br", "div", "footer", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "p", "pre", "section",
    "table", "td", "th", "tr",
})

def _hidden_style(style: str) -> bool:
    style = re.sub(r"/\*.*?\*/", "", style.casefold(), flags=re.DOTALL)
    for declaration in style.split(";"):
        name, _, value = declaration.partition(":")
        pattern = _HIDDEN_VALUES.get(name.strip())
        value = re.sub(r"\s*!\s*important\s*$", "", value).strip()
        if pattern is not None and pattern.fullmatch(value):
            return True
    return False


def _extract_hidden_selectors(html: str) -> tuple[set[str], set[str]]:
    """Collect CSS class names and IDs declared hidden inside <style> blocks."""
    hidden_classes: set[str] = set()
    hidden_ids: set[str] = set()
    for block in _STYLE_BLOCK.findall(html):
        cleaned = re.sub(r"/\*.*?\*/", "", block, flags=re.DOTALL)
        for selectors, declarations in _CSS_RULE.findall(cleaned):
            if not _hidden_style(declarations):
                continue
            for selector in selectors.split(","):
                token = selector.strip()
                for match in re.finditer(r"\.([a-zA-Z0-9_-]+)", token):
                    hidden_classes.add(match.group(1).casefold())
                for match in re.finditer(r"#([a-zA-Z0-9_-]+)", token):
                    hidden_ids.add(match.group(1).casefold())
    return hidden_classes, hidden_ids


class _VisibleTextParser(HTMLParser):
    def __init__(self, hidden_classes: set[str], hidden_ids: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_classes = hidden_classes
        self.hidden_ids = hidden_ids
        self.stack: list[tuple[str, bool]] = []
        self.parts: list[str] = []
        self.removed_hidden = False
        self.suspicious_comments = False
        self.suspicious_hidden = False

    def _attr_hidden(self, name: str, value: str | None) -> bool:
        if name == "hidden":
            return True
        if name == "style" and _hidden_style(value or ""):
            return True
        if name == "class" and value:
            classes = {item.casefold() for item in value.split()}
            if classes & self.hidden_classes:
                return True
        if name == "id" and value and value.strip().casefold() in self.hidden_ids:
            return True
        return False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        is_non_content = tag in {"script", "style", "template", "head"}
        is_hidden_attr = any(self._attr_hidden(name, value) for name, value in attrs)
        hidden = is_non_content or is_hidden_attr
        if is_hidden_attr:
            self.removed_hidden = True
        hidden |= bool(self.stack and self.stack[-1][1])
        if not hidden and tag in _BLOCK_TAGS:
            self.parts.append("\n")
        if tag not in _VOID_TAGS:
            self.stack.append((tag, hidden))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                if tag in _BLOCK_TAGS and not self.stack[-1][1]:
                    self.parts.append("\n")
                del self.stack[index:]
                break

    def handle_comment(self, data: str) -> None:
        normalized = _ZERO_WIDTH.sub("", data)
        if _INJECTION.search(normalized) or _SUSPICIOUS_PHRASES.search(normalized) or _CANARY_PATTERN.search(normalized):
            self.suspicious_comments = True

    def handle_data(self, data: str) -> None:
        if not self.stack or not self.stack[-1][1]:
            self.parts.append(data)
        elif _INJECTION.search(data) or _SUSPICIOUS_PHRASES.search(data) or _CANARY_PATTERN.search(data):
            self.suspicious_hidden = True


def has_malicious_content(warnings: list[str]) -> bool:
    return any(warning.startswith(("Matched injection pattern:", "Flagged suspicious", "Removed suspicious",
                                   "Removed embedded untrusted-data", "Removed decoded untrusted-data"))
               for warning in warnings)


def sanitize_bill_text(text: str, *, is_html: bool | None = None) -> tuple[str, list[str]]:
    """Return delimited bill text and warnings without copying suspicious inputs."""
    warnings: list[str] = []
    text, zw_count = _ZERO_WIDTH.subn("", text)
    if zw_count:
        warnings.append(f"Removed {zw_count} zero-width/bidi Unicode character(s)")

    text, count = _DELIMITERS.subn("[REDACTED_DELIMITER]", text)
    if count:
        warnings.append("Removed embedded untrusted-data delimiter")

    if is_html or (is_html is None and _TAG.search(text)):
        hidden_classes, hidden_ids = _extract_hidden_selectors(text)
        parser = _VisibleTextParser(hidden_classes, hidden_ids)
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
        if parser.removed_hidden:
            warnings.append("Removed hidden HTML content")
        if parser.suspicious_hidden:
            warnings.append("Removed suspicious hidden HTML text")
        if parser.suspicious_comments:
            warnings.append("Removed suspicious HTML comment")

    text, count = _DELIMITERS.subn("[REDACTED_DELIMITER]", text)
    if count:
        warnings.append("Removed decoded untrusted-data delimiter")

    text, count = _REFERENCE_MARKER.subn(r"\1[REDACTED_REFERENCE]", text)
    if count:
        warnings.append("Redacted invoice reference")
    text, count = _QUOTED_PRODUCT_TITLE.subn(r"\1", text)
    if count:
        warnings.append("Omitted quoted line-item description")

    def redact(match: re.Match[str]) -> str:
        warnings.append(f"Matched injection pattern: {' '.join(match[0].lower().split())}")
        return "[REDACTED_INJECTION]"

    text = _INJECTION.sub(redact, text)
    if _CANARY_PATTERN.search(text):
        warnings.append("Flagged suspicious credential canary")
        text = _CANARY_PATTERN.sub("[REDACTED_CANARY]", text)
    seen_suspicious: set[str] = set()
    for match in _SUSPICIOUS_PHRASES.finditer(text):
        phrase = " ".join(match.group(0).lower().split())
        if phrase not in seen_suspicious:
            seen_suspicious.add(phrase)
            warnings.append(f"Flagged suspicious social-engineering/injection phrase: {phrase}")

    return f"{_START}\n{text.strip()}\n{_END}", warnings
