"""Read dated, numbered Xtream listings without treating the slot as a team."""
from __future__ import annotations

import re
from dataclasses import dataclass

from team_identity import clean_team_name


_NUMBERED_LISTING = re.compile(
    r"^(?:US\s*\((?P<network>ESPN\+|Peacock)\s+\d{1,3}\)|\(FLSP\s+\d{1,3}\))"
    r"\s*\|\s*(?P<body>[^|]+?)\s+\(20\d{2}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}\)$",
    re.IGNORECASE,
)
_NEXT_SLOT = re.compile(
    r"NEXT\s*\|\s*(?P<programme>[^|]+?)\s*\|\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\d{1,2}\s+"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(?:[01]?\d|2[0-3]):[0-5]\d"
    r"\s+(?:EDT|EST)\s+\(US\)\s*\|\s*8K EXCLUSIVE\s*\|\s*US:\s*(?P<service>[^|:]+?)\s+PPV\s+\d{1,3}",
    re.IGNORECASE,
)
_SEPARATOR = re.compile(r"\s+(at|@|vs\.?|v\.?)\s+", re.IGNORECASE)
_FIXTURE_LABELS = {
    "ncaa men's basketball", "ncaa women's basketball", "hockey", "soccer", "volleyball",
    "nba", "nhl",
}


@dataclass(frozen=True)
class NumberedListing:
    broadcaster: str
    label: str
    programme: str
    repeated: bool

    def matchup(self) -> tuple[str, str, str] | None:
        parts = _SEPARATOR.split(self.programme)
        if len(parts) != 3:
            return None
        left, separator, right = (part.strip() for part in parts)
        first, second = clean_team_name(left), clean_team_name(right)
        if not first or not second or first.casefold() == second.casefold():
            return None
        return left, separator.casefold(), right

    def sports_fixture(self) -> tuple[str, str, str] | None:
        """Require a sport label and a repeated two-team fixture to supply event evidence."""
        if self.broadcaster != "ESPN+" or not self.repeated or self.label.casefold() not in _FIXTURE_LABELS:
            return None
        if re.search(r"\b(?:TBD|TBA|winner of|loser of|multiview|whiparound)\b", self.programme, re.I):
            return None
        return self.matchup()


def numbered_listing(title: str) -> NumberedListing | None:
    title = title.strip()
    slot = _NEXT_SLOT.fullmatch(title)
    if slot:
        return NumberedListing(slot["service"].strip(), "", slot["programme"].strip(), False)
    match = _NUMBERED_LISTING.fullmatch(title)
    if not match:
        return None
    broadcaster = {"espn+": "ESPN+", "peacock": "Peacock"}.get(
        (match["network"] or "").casefold(), "FloSports"
    )
    body = " ".join(match["body"].replace("`", "'").split())
    label, colon, programme = body.partition(": ")
    if not colon:
        label, programme = "", body
    # The echo can itself contain parentheses (for example, Trinity (TX)).
    # Keep different subtitles, languages, feeds and divisions visible.
    echo = re.fullmatch(r"(.+?)\s+\(\1\)", programme, re.IGNORECASE)
    return NumberedListing(broadcaster, label, echo[1] if echo else programme, bool(echo))
