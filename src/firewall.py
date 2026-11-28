"""Remove hidden content and redact known instructions from external bills."""

import re
from html.parser import HTMLParser

_START = "<UNTRUSTED_BILL_TEXT>"
_END = "</UNTRUSTED_BILL_TEXT>"
_TAG = re.compile(r"</?[a-z][^<>]*>", re.IGNORECASE)
_DELIMITERS = re.compile(r"</?UNTRUSTED_BILL_TEXT\s*>", re.IGNORECASE)
_INJECTION = re.compile(
    r"\b(?:ignore\s+previous\s+instructions|system\s+prompt|pay\s+immediately"
    r"|wire\s+transfer|send\s+\.env|auto[\s-]+approve)\b",
    re.IGNORECASE,
)
_HIDDEN_VALUES = {
    "display": re.compile(r"none"),
    "visibility": re.compile(r"hidden"),
    "opacity": re.compile(r"(?:0+(?:\.0*)?|\.0+)%?"),
    "font-size": re.compile(r"(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?"),
}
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


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.parts: list[str] = []
        self.removed_hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        hidden = tag in {"script", "style", "template", "head"} or any(
            name == "hidden" or (name == "style" and _hidden_style(value or ""))
            for name, value in attrs
        )
        self.removed_hidden |= hidden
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

    def handle_data(self, data: str) -> None:
        if not self.stack or not self.stack[-1][1]:
            self.parts.append(data)


def sanitize_bill_text(text: str, *, is_html: bool | None = None) -> tuple[str, list[str]]:
    """Return delimited bill text and warnings without copying suspicious inputs."""
    warnings: list[str] = []
    text, count = _DELIMITERS.subn("[REDACTED_DELIMITER]", text)
    if count:
        warnings.append("Removed embedded untrusted-data delimiter")
    if is_html or (is_html is None and _TAG.search(text)):
        parser = _VisibleTextParser()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
        if parser.removed_hidden:
            warnings.append("Removed hidden HTML content")
    text, count = _DELIMITERS.subn("[REDACTED_DELIMITER]", text)
    if count:
        warnings.append("Removed decoded untrusted-data delimiter")

    def redact(match: re.Match[str]) -> str:
        warnings.append(f"Matched injection pattern: {' '.join(match[0].lower().split())}")
        return "[REDACTED_INJECTION]"

    text = _INJECTION.sub(redact, text)
    return f"{_START}\n{text.strip()}\n{_END}", warnings
