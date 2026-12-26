"""Brightbean's templates as the panel gets them: in German, and without the person's name."""

import re
from typing import Any

from gateway.templates_de import NAMES, TEXTS, WORDS

#: Not every channel gives a name, and "Hi , thanks" looks like a mistake.
NAME_IN_TEXT = re.compile(r",?\s*\{\{\s*first_name\s*\}\}")
READ = {"text", "question", "label", "title", "subtitle", "invalid_text"}
NAMED = {"name", "tag", "field", "value", "key"}
#: Lists of what a person writes.
TYPED = {"keywords", "include_keywords", "exclude_keywords"}
#: The importer finds a tag or field by its folded name.
FOLDED = {name.casefold(): german.casefold() for name, german in NAMES.items()}


def rework(value: Any, key: str = "", typed: bool = False) -> Any:
    """The same document, with every text a person reads or writes replaced."""
    if isinstance(value, dict):
        return {k: rework(v, k, typed or k in TYPED) for k, v in value.items()}
    if isinstance(value, list):
        # Public answers are a list called "texts".
        items = [rework(item, "text" if key == "texts" else key, typed) for item in value]
        return _once(items) if key in TYPED else items
    if not isinstance(value, str):
        return value
    if typed and (key == "text" or key in TYPED):
        return WORDS.get(value, value)
    if key in READ:
        return "\n\n".join(TEXTS.get(part, part) for part in NAME_IN_TEXT.sub("", value).split("\n\n"))
    if key in NAMED:
        return NAMES.get(value) or FOLDED.get(value, value)
    return value


def _once(words: list[Any]) -> list[Any]:
    """Two English words can have one German word."""
    seen: dict[str, Any] = {}
    for word in words:
        seen.setdefault(str(word["text"] if isinstance(word, dict) else word).casefold(), word)
    return list(seen.values())
