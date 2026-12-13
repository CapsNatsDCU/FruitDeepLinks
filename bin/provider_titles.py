"""Read dated, numbered Xtream listings without treating the slot as a team."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from team_identity import clean_team_name


_NUMBERED_LISTING = re.compile(
    r"^(?:US\s*\((?P<network>ESPN\+|Peacock)\s+\d{1,3}\)|\(FLSP\s+\d{1,3}\)"
    r"|\(US\)\s*\((?P<btn>BTN\+)\s+\d{1,3}\))"
    r"\s*\|\s*(?P<body>[^|]+?)\s+\(20\d{2}-\d{2}-\d{2}\s+\d{1,2}:\d{2}:\d{2}\)$",
    re.IGNORECASE,
)
_NEXT_SLOT = re.compile(
    r"NEXT\s*\|\s*(?P<programme>[^|]+?)\s*\|\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\d{1,2}\s+"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(?:[01]?\d|2[0-3]):[0-5]\d"
    r"\s+(?:EDT|EST)\s+\(US\)\s*\|\s*8K EXCLUSIVE\s*\|\s*US:\s*(?P<service>[^|:]+?)\s+PPV\s+\d{1,3}",
    re.IGNORECASE,
)
_DAZN_SLOT = re.compile(
    r"NEXT\s*\|\s*(?P<programme>[^|]+?)\s*\|\s*(?:(?P<episode>Episode \d+)\s*\|\s*)?"
    r"(?P<league>[^|]+?)\s*\|\s*"
    r"20\d{2}-\d{2}-\d{2}\s*\|\s*(?:[01]?\d|2[0-3]):[0-5]\d\s+\(GMT\)\s*\|\s*"
    r"8K EXCLUSIVE\s*\|\s*US:\s*DAZN PPV \d{1,3}", re.IGNORECASE,
)
_DAZN_SUPPORT_PROGRAMME = re.compile(
    r"\b(?:preview|show|press conference|weigh[ -]?in|watch[ -]?along)\b", re.IGNORECASE,
)
# Match the full competition segment. A bare "Premier League" in a mixed
# sports feed cannot identify either the sport or the country.
_DAZN_COMPETITIONS = {
    "super league basketball": "basketball",
    "frauen bundesliga": "soccer",
    "caf u-17 africa cup of nations qualifiers": "soccer",
    "tt premier league - trinidad and tobago": "soccer",
    "1st division - albania": "soccer",
    "higher league - ethiopia": "soccer",
    "national super league - mauritius": "soccer",
    "premier league - seychelles": "soccer",
    "premier league - eswatini": "soccer",
    "premier league - sierra leone": "soccer",
    "championship league - tanzania": "soccer",
    "premier league - antigua": "soccer",
    "campionato - san marino": "soccer",
    "première division - mali": "soccer",
    "ligue 1 - burkina faso": "soccer",
    "first division league - oman": "soccer",
    "division 1 - uae": "soccer",
}
_SEPARATOR = re.compile(r"\s+(at|@|vs\.?|v\.?)\s+", re.IGNORECASE)
_COLLEGE_SLOT = re.compile(
    r"NCAA(?P<division>[MW]):\s*(?P<programme>[^|:]+?)\s+@\s+"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\s+"
    r"(?:0?[1-9]|1[0-2]):[0-5]\d\s*[AP]M\s*:\s*NCAAB\s+\d{1,3}", re.I)
_FIXTURE_LABELS = {
    "ncaa men's basketball", "ncaa women's basketball", "hockey", "soccer", "volleyball",
    "nba", "nhl", "basketball", "swimming and diving", "spanish laliga", "spanish laliga 2",
}
_FLO_SPORTS = {"flohockey": "ice_hockey", "florugby": "rugby"}
_LALIGA_LABELS = {"spanish laliga", "spanish laliga 2"}
_BTN_LABELS = {
    "basketball (m)": "NCAA Men's Basketball",
    "basketball (w)": "NCAA Women's Basketball",
    "ice hockey (m)": "NCAA Men's Ice Hockey",
    "ice hockey (w)": "NCAA Women's Ice Hockey",
    "wrestling": "NCAA Wrestling",
}


@dataclass(frozen=True)
class NumberedListing:
    broadcaster: str
    label: str
    programme: str
    repeated: bool
    sport: str | None = None

    @property
    def spanish_audio(self) -> bool:
        return (self.broadcaster == "ESPN+" and self.label.casefold() in _LALIGA_LABELS
                and self.programme.casefold().endswith(" (esp)"))

    def matchup(self, *, strip_audio_label: bool = False) -> tuple[str, str, str] | None:
        programme = self.programme
        if strip_audio_label and self.spanish_audio:
            programme = programme[:-6].rstrip()
        parts = _SEPARATOR.split(programme)
        if len(parts) != 3:
            return None
        left, separator, right = (part.strip() for part in parts)
        first, second = clean_team_name(left), clean_team_name(right)
        if not first or not second or first.casefold() == second.casefold():
            return None
        return left, separator.casefold(), right

    def sports_fixture(self) -> tuple[str, str, str] | None:
        """Recognize the explicit fixture grammar for each supported provider."""
        if self.broadcaster == "BTN+":
            if self.label not in _BTN_LABELS.values() or re.search(
                r"\b(?:media day|showcase|exhibition|meet the|preview|press conference)\b", self.programme, re.I
            ):
                return None
        elif self.broadcaster == "ESPN+":
            if not self.repeated or self.label.casefold() not in _FIXTURE_LABELS:
                return None
        elif self.broadcaster == "FloSports":
            if not self.repeated or self.label.casefold() not in _FLO_SPORTS:
                return None
        elif self.broadcaster not in {"DAZN", "NCAAB PPV"} or not self.sport:
            return None
        if re.search(r"\b(?:TBD|TBA|winner of|loser of|multiview|whiparound)\b", self.programme, re.I):
            return None
        pair = self.matchup(strip_audio_label=True)
        if self.broadcaster == "BTN+" and pair and pair[1] not in {"at", "@"}:
            return None
        return pair


def is_dazn_support_programme(title: str) -> bool:
    """An explicitly marked episode or companion show in a dated DAZN slot."""
    slot = _DAZN_SLOT.fullmatch(title.strip())
    return bool(slot and (slot["episode"] or _DAZN_SUPPORT_PROGRAMME.search(slot["programme"])))


@lru_cache(maxsize=2048)
def numbered_listing(title: str) -> NumberedListing | None:
    title = title.strip()
    college = _COLLEGE_SLOT.fullmatch(title)
    if college:
        label = "NCAA Men's Basketball" if college["division"].upper() == "M" else "NCAA Women's Basketball"
        return NumberedListing("NCAAB PPV", label, college["programme"], False, "basketball")
    dazn = _DAZN_SLOT.fullmatch(title)
    if dazn:
        league = dazn["league"]
        sport = _DAZN_COMPETITIONS.get(league.casefold())
        if sport and not dazn["episode"] and not _DAZN_SUPPORT_PROGRAMME.search(dazn["programme"]):
            return NumberedListing("DAZN", league, dazn["programme"], False, sport)
        return None
    slot = _NEXT_SLOT.fullmatch(title)
    if slot:
        return NumberedListing(slot["service"].strip(), "", slot["programme"].strip(), False)
    match = _NUMBERED_LISTING.fullmatch(title)
    if not match:
        return None
    broadcaster = {"espn+": "ESPN+", "peacock": "Peacock", "btn+": "BTN+"}.get(
        (match["network"] or match["btn"] or "").casefold(), "FloSports"
    )
    body = " ".join(match["body"].replace("`", "'").split())
    label, colon, programme = body.partition(": ")
    if not colon:
        label, programme = "", body
    if match["btn"]:
        label = _BTN_LABELS.get(label.casefold(), label)
        programme = programme.replace("_", " ")
    if broadcaster == "FloSports" and label.casefold() in _FLO_SPORTS:
        # The bracketed number identifies the stream listing, not a team.
        programme = re.sub(r"\s+\[\d+\]$", "", programme).replace("_", " ")
    # The echo can itself contain parentheses (for example, Trinity (TX)).
    # Keep different subtitles, languages, feeds and divisions visible.
    echo = re.fullmatch(r"(.+?)\s+\(\1\)", programme, re.IGNORECASE)
    sport = _FLO_SPORTS.get(label.casefold()) if broadcaster == "FloSports" else None
    if broadcaster == "ESPN+" and label.casefold() in _LALIGA_LABELS:
        sport = "soccer"
    return NumberedListing(broadcaster, label, echo[1] if echo else programme, bool(echo), sport)
