"""Search syntax of MediathekViewWeb, so its users find their way: selectors narrow words to one field.

``!ard`` channel, ``#tatort`` topic, ``+mord`` title, ``*berlin`` description, ``>80`` at least 80 minutes,
``<10`` at most 10 minutes. Words after a selector joined by commas must all occur (``#sturm,der,liebe``); the same
selector twice means either (``!ard !zdf``); everything else must match together. Free words search topic and title,
only the title once a topic selector is given (as MediathekViewWeb does). Case does not matter. Every word counts
as a word prefix, like the free words. Both sources understand the syntax, so subscriptions may use it too.

Not in MediathekViewWeb: ``"rote rosen"`` finds only these whole words in a row, also after a selector
(``#"rote rosen"``). A hyphen before any part leaves out what the part finds: ``-mord`` (in topic or title, also with
a topic selector), ``-"rote rosen"``, ``-!ard``, ``-#tatort``, ``->80`` (films of unknown length stay).
"""

import math
import re
from dataclasses import dataclass, fields

SELECTORS = {"!": "channels", "#": "topics", "+": "titles", "*": "descriptions"}
# Hyphen, selector, then a phrase or a word. Only a hyphen after a space excludes ("Ku-Damm", "Titanic"-Rätsel do not).
# Phones type „…“; an open quote runs to the end.
_PART = re.compile(r'(?=\S)((?<!\S)-)?([!#+*<>]?)(?:["„“”]([^"„“”]*)["„“”]?|(\S*))')
MAX_MINUTES = 100_000  # longer than any broadcast; keeps the bound inside SQLite integers


@dataclass(frozen=True, slots=True)
class Query:
    """A word in double quotes is a phrase: whole words in a row."""

    words: tuple[str, ...] = ()
    # One entry per selector: words that must all occur; the entries of one field are alternatives.
    channels: tuple[tuple[str, ...], ...] = ()
    topics: tuple[tuple[str, ...], ...] = ()
    titles: tuple[tuple[str, ...], ...] = ()
    descriptions: tuple[tuple[str, ...], ...] = ()
    min_seconds: int | None = None
    max_seconds: int | None = None
    # Exclusions: where (a name of ``SELECTORS``, or "words" like the free words) and what.
    excluded: tuple[tuple[str, tuple[str, ...]], ...] = ()
    excluded_seconds: tuple[tuple[str, int], ...] = ()  # (">", 4800): not 80 minutes or more; one per bound

    @property
    def empty(self) -> bool:
        return not any(getattr(self, f.name) not in ((), None) for f in fields(self))

    @property
    def needs_descriptions(self) -> bool:
        """Whether a selector or an exclusion looks at descriptions, which may not be indexed."""
        return bool(self.descriptions) or "descriptions" in dict(self.excluded)


def _minutes(text: str) -> int | None:
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        return None
    return round(min(value, MAX_MINUTES) * 60) if math.isfinite(value) and value >= 0 else None


def parse(text: str) -> Query:
    words: list[str] = []
    groups: dict[str, list[tuple[str, ...]]] = {name: [] for name in SELECTORS.values()}
    bounds: dict[str, int | None] = {">": None, "<": None}
    excluded: list[tuple[str, tuple[str, ...]]] = []
    excluded_seconds: dict[str, int] = {}
    for hyphen, selector, phrase, word in _PART.findall(text.lower()):
        parts = (f'"{phrase}"',) if phrase.strip() else tuple(p for p in word.split(",") if p)
        if selector in bounds:
            if (seconds := _minutes(word)) is not None:
                if hyphen:
                    widest = min if selector == ">" else max  # "->80 ->60" leaves out what either finds
                    excluded_seconds[selector] = widest(seconds, excluded_seconds.get(selector, seconds))
                else:
                    bounds[selector] = seconds
        elif hyphen and parts:
            excluded.append((SELECTORS.get(selector, "words"), parts))
        elif selector and parts:
            groups[SELECTORS[selector]].append(parts)
        else:
            words += parts
    return Query(
        words=tuple(words),
        channels=tuple(groups["channels"]),
        topics=tuple(groups["topics"]),
        titles=tuple(groups["titles"]),
        descriptions=tuple(groups["descriptions"]),
        min_seconds=bounds[">"],
        max_seconds=bounds["<"],
        excluded=tuple(excluded),
        excluded_seconds=tuple(excluded_seconds.items()),
    )
