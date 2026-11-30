"""Transient terminal forms and the collapsed transcript for Watchtower setup."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea
from rich.console import Console

BANNER = (
    "  █▀▀█ ▀█▀ █   █   █▀▀▀ ▄▀▀▄ ▀█▀ █▀▀▀\n"
    "  █▀▀▄  █  █   █   █ ▀█ █▄▄█  █  █▀▀\n"
    "  █▄▄█ ▄█▄ █▄▄ █▄▄ █▄▄█ █  █  █  █▄▄▄   v0.1.0"
)
SUBTITLE = "  Watchtower Setup · Autonomous bill-auditing agent"
RULE = "  ───────────────────────────────────────────────────────"
ACCENT = "#64dec1"
MUTED = "#889b9b"
NAV_HINT = "└  ↑/↓ navigate · Enter confirm · Ctrl+C cancel"
STYLE = Style.from_dict({"accent": f"bold {ACCENT}", "muted": MUTED, "error": "#e5bd75"})


def header(console: Console) -> None:
    console.print(BANNER, style=f"bold {ACCENT}", soft_wrap=True)
    console.print()
    console.print(SUBTITLE, highlight=False)
    console.print(RULE, style=MUTED)
    console.print()


def _bindings() -> KeyBindings:
    keys = KeyBindings()

    @keys.add("c-c", eager=True)
    @keys.add("c-d", eager=True)
    def cancel(event):
        event.app.exit(exception=KeyboardInterrupt())

    return keys


def _window(text, *, focusable=False):
    return Window(FormattedTextControl(text, focusable=focusable, show_cursor=False),
                  wrap_lines=True, dont_extend_height=True, always_hide_cursor=True)


@dataclass(frozen=True)
class Step:
    number: int
    total: int
    title: str

    def heading(self, total=None):
        return f"◆  Step {self.number} of {total or self.total} · {self.title}"

    def _top(self, lines, total=None):
        parts = [("class:accent", self.heading(total)), ("class:muted", "\n│")]
        for line in lines:
            parts.append(("class:muted", f"\n│  {line}"))
        if lines:
            parts.append(("class:muted", "\n│"))
        return parts

    def choose(self, options: Sequence[tuple[str, str]], *, notes=(), totals=()) -> int:
        """Each option has a label and description. Mode choices also select a step count."""
        selected = 0
        keys = _bindings()

        @keys.add("up")
        @keys.add("down")
        def move(event):
            nonlocal selected
            delta = -1 if event.key_sequence[0].key == "up" else 1
            selected = (selected + delta) % len(options)

        @keys.add("enter")
        def confirm(event):
            event.app.exit(result=selected)

        def menu():
            parts = self._top(notes, totals[selected] if totals else self.total)
            for i, (label, description) in enumerate(options):
                active = i == selected
                parts.extend([("class:muted", "\n│  "),
                              ("class:accent" if active else "", ("❯ ● " if active else "  ○ ") + label),
                              ("class:muted", f"\n│      {description}\n│")])
            parts.append(("class:muted", "\n" + NAV_HINT))
            return parts

        return Application(layout=Layout(_window(menu, focusable=True)), key_bindings=keys,
                           style=STYLE, erase_when_done=True).run()

    def read(self, label: str, *, default="", secret=False, notes=(),
             validate: Callable[[str], str | None] | None = None) -> str:
        error = ""

        def accept(buffer):
            nonlocal error
            value = buffer.text.strip() or default
            error = validate(value) if validate else ""
            if not error:
                get_app().exit(result=value)
            return True

        prompt = f"│  {label}" + (f" [{default}]" if default else "") + "  "
        field = TextArea(multiline=False, password=secret, prompt=[("class:accent", prompt)],
                         accept_handler=accept)

        def footer():
            message = [("class:error", f"│  {error}\n")] if error else []
            return [*message, ("class:muted", "└  Enter confirm · Ctrl+C cancel")]

        layout = Layout(HSplit([_window(self._top(notes)), field, _window(footer)]), focused_element=field)
        return Application(layout=layout, key_bindings=_bindings(), style=STYLE, erase_when_done=True).run()

    def review(self, console: Console, lines) -> None:
        console.print(self.heading(), style=f"bold {ACCENT}", highlight=False)
        for line in lines:
            console.print(f"│  {line}", style=MUTED, markup=False, highlight=False)

    def done(self, console: Console, answer: str) -> None:
        console.print(f"◇  {self.title} · {answer}", style=MUTED, markup=False, highlight=False)
