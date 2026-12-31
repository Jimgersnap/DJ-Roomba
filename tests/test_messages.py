"""All texts that the bot sends follow the same style."""

import ast
import re
import unittest
from typing import Iterator, Tuple

from musicbot import exceptions

from .helpers import ROOT

# what makes a text a message.  HelpfulError is only shown in the console.
MARKERS = {"_D", "_Dn", "Response", "ErrorResponse", "respond"} | {
    name
    for name, error in vars(exceptions).items()
    if isinstance(error, type)
    and issubclass(error, exceptions.MusicbotException)
    and error is not exceptions.HelpfulError
}
RULES = {
    "one space after a colon": r":  ",
    "a period instead of ! or ...": r"(!|\.\.\.|…)(\s|$)",
    "no (s), use _Dn() for one and many": r"\(s\)",
    "the bot is 'I'": r"\b([Tt]he bot|Bot|DJ[ -]Roomba)\b",
    "it is a server": r"\b[Gg]uilds?\b",
    "it is a song": r"\b([Tt]racks?|[Vv]ideos?|[Ee]ntry|[Ee]ntries)\b",
    "it is a block list": r"\b[Bb]lacklist\b",
    "headings are bold": r"^#+ \w",
    "a sentence ends with a period": r"^[A-Z].*\w$",
}


class MessageStyleTest(unittest.TestCase):
    def messages(self) -> Iterator[Tuple[str, str]]:
        """The place and the text of every message in the code."""
        for file in sorted((ROOT / "musicbot").rglob("*.py")):
            for call in ast.walk(ast.parse(file.read_text(encoding="utf8"))):
                if not isinstance(call, ast.Call):
                    continue
                name = getattr(call.func, "id", getattr(call.func, "attr", ""))
                if name not in MARKERS:
                    continue
                for arg in call.args:
                    for node in ast.walk(arg) if name == "_Dn" else [arg]:
                        if isinstance(node, ast.Constant) and node.value:
                            yield f"{file.name}:{node.lineno}", str(node.value)

    def test_style(self) -> None:
        texts = list(self.messages())
        self.assertGreater(len(texts), 300)
        for place, text in texts:
            # names of options and commands, and links, can have any form.
            words = re.sub(r"%\(\w+\)s|`[^`]*`|<[^>]*>", "`x`", text).strip()
            for rule, pattern in RULES.items():
                if " " in words:
                    with self.subTest(rule, place=place, text=text):
                        self.assertNotRegex(words, re.compile(pattern, re.MULTILINE))
