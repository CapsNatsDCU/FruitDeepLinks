# Sports knowledge catalog

Fruit resolves sports events from a local catalog.  It never calls an Internet
API while importing Apple/Xtream/ESPN records or allocating lanes.

The catalog is identity data, not a schedule: sports, leagues, teams, safe
aliases, source IDs, and recurring racing-event/venue/session vocabulary.  A
live event still enters through the normal canonical-event pipeline.

## Refresh, rules, and Local AI

Refresh is the only canonical materialization boundary: provider observations
are resolved to canonical events, their playables are grouped, then Sports
Rules set event scheduling priority.  Playable ranking is separate and chooses
the best broadcast only after the scheduler selects the real-world event.
Provider capacity is checked across overlapping selected playables, so Fruit
tries the next broadcast for the same canonical event before dropping it.

My Sports and catalog GET APIs only read this materialized state. They never
refresh providers, synchronize canonical events, invoke Local AI, or write the
database. Manual and scheduled refreshes both use the configured bounded Local
AI request budget. Local AI is optional and is asked only when provider data,
deterministic parsing, and catalog matching leave the record unresolved. The
saved `ai_first` preference is ignored for refresh; it remains readable for
older installations. AI output is untrusted metadata that the local
deterministic resolver must validate; it cannot create canonical authority,
select a stream, or schedule a lane. Sports Catalog AI review is an explicit
operator action and does not run during refresh.

## Outside schedule coverage

The **My Sports → Outside Schedule Coverage** panel maintains an operator-
selected list of leagues to compare with Fruit's observed events.  The default
priority set is NFL, NHL, MLB, NBA, MLS, UEFA Champions League, English Premier
League, Formula 1, NASCAR Cup, IndyCar, NCAA FBS, and UFL.  Each league can be
enabled or disabled with a checkbox.

All default leagues use public ESPN schedule feeds without an API key or paid
search credits. Team leagues fetch each calendar month intersecting the bounded
coverage window, merging the results only after every month succeeds. This avoids
ESPN's failing date-range requests and year-wide response truncation. An invalid,
failed or capped response retains the prior snapshot and reports a failed check.
NCAA FBS currently caps its public feed at 25 entries; Fruit reports that limit
instead of treating a partial response as a complete team schedule.
Formula 1, NASCAR Cup, IndyCar and UFL retain their season/year feeds.

The scheduled refresh runs at most every 72 hours; **Outside Schedule Coverage → Check now** in
My Sports refreshes it explicitly. A source change also triggers a scheduled
refresh even when the prior run is still within that interval.

External events live only in `sports_schedule_reference_events`.  They can
report `missing_from_ingestion`, `no_playable`, `playable_found`, or
`scheduled`, but they never create canonical events, select streams, or make an
event scheduling-eligible.  **Check now** runs the same bounded audit on demand.

## Ownership and precedence

Fruit-generated IDs remain the canonical IDs.  Upstream IDs (including a
Wikidata Q-ID) live in `catalog_entity_provenance`; they cannot replace a Fruit
ID.  Manual/operator-confirmed mappings and aliases are retained on refresh.
An incoming external ID that already points to another Fruit entity is reported
as a conflict and no changes are applied.  The updater has no delete or
automatic-merge operation.

Provider participant IDs observed during event refresh remain on the event's
participant observation. They no longer create confidence-1 team mappings.
Only an operator-confirmed source mapping can bind one to a Fruit team; a
conflicting later observation goes to Catalog Needs attention without changing
that mapping. Historical automatic mappings remain visible as unconfirmed data
and do not qualify a catalog merge rehearsal.
Opaque values supplied in sport or league name fields, such as numeric IDs or
Q-IDs, likewise cannot establish event scope unless an operator maps the label
to an existing Fruit sport or league.

Xtream category names and IDs are discovery context. An unmapped category can
be shown to the local parser as a hint, but cannot supply independent sport or
league evidence or make a fixture schedulable. To review a category without
provider traffic, run `python3 bin/audit_provider_categories.py --db-copy
/path/to/fruit-copy.db --compare-db-copy /path/to/later-fruit-copy.db --output
/path/to/category-audit.json`. The report summarizes title and EPG context,
conflicts, and category drift; it never approves a mapping. After inspecting
the observations against an independent schedule or roster, an operator can
save a classification mapping with source `xtream:category` and label
`category ID | exact category name`. A changed ID or name stops that mapping
from applying. Title or structured metadata that conflicts with the mapped
category takes precedence.
Participants without independently established league scope remain event
names for review; they do not create new Fruit team identities.
The next canonical refresh re-evaluates earlier inferred matches under this
policy. If a source moves to a different canonical event, its unreferenced old
event is retained as superseded history and omitted from coverage and counts.

The offline team merge rehearsal requires operator-confirmed sport and league
parent provenance plus an operator-confirmed target team mapping before it
calls a name-pattern pair a shadow proposal. Matching Fruit scope IDs alone
are insufficient. Shadow proposals still never authorize a merge.

At runtime an alias is accepted only when it exactly and uniquely identifies a
team within the current sport and league and an operator has confirmed the
alias. Imported aliases remain visible for review, but cannot resolve a team
until confirmed. Generic unconfirmed one-word source aliases are not imported
as resolver aliases. This deliberately keeps records such as `Capitals` or
`Nationals` unresolved instead of risking a false merge.

## Sources

- **Wikidata** is the preferred broad baseline.  The included bounded query at
  `docs/sources/wikidata-major-sports.rq` seeds the requested leagues.  The
  separately bounded TheSportsDB source verifies/refreshes current major-team
  rosters; a custom bounded Wikidata query can add source-backed aliases or
  locations when expanding scope.  Q-IDs remain provenance only.
- **TheSportsDB** is optional bounded enrichment for league membership, team
  names, alternates, and source IDs.  Its results are cached and rate-spaced;
  no credential is stored in Fruit.  `THESPORTSDB_API_KEY`, when set by the
  operator, is read only for that process.
- **OpenLigaDB** is an optional, explicit league/season soccer supplement.  It
  is not treated as a global soccer authority.
- Official league/series data should be converted to the documented normalized
  JSON record format and supplied with `--source json --records ...`; this is
  an update boundary, not a live scraper dependency.

The compact bootstrap seeds the requested major league/series, stable racing
event identities, and a small offline My Sports usability set (including the
Washington teams and D.C. United).  It is not a full hand-maintained roster;
run source updates to obtain wider team coverage and imported provenance.

## Updating

All commands preview by default; use `--apply` only after inspecting the JSON
plan.  The database path must be the normal Fruit database, not a copied guide.

```sh
python3 bin/update_sports_catalog.py --db data/fruit.db
python3 bin/update_sports_catalog.py --db data/fruit.db --source bootstrap --apply
python3 bin/update_sports_catalog.py --db data/fruit.db --source thesportsdb
python3 bin/update_sports_catalog.py --db data/fruit.db --source bootstrap \
  --source wikidata --source thesportsdb
python3 bin/update_sports_catalog.py --db data/fruit.db --source openligadb \
  --openligadb-league bl1 --season 2026
```

Cached source responses default to `data/cache/sports_catalog`; delete that
cache only when an operator deliberately wants a fresh remote fetch, or pass
`--refresh` to fetch it again.  A failed or partial source fetch occurs before any apply transaction, so it cannot alter
the selected catalog or existing guide.

## Normalized record format

```json
{
  "entity_type": "team",
  "name": "Washington Capitals",
  "sport": "Ice hockey",
  "league": "NHL",
  "aliases": ["Washington Caps", "WSH"],
  "source": "wikidata",
  "external_ids": {"wikidata": "Q..."},
  "source_url": "https://www.wikidata.org/wiki/Q...",
  "provenance": {"last_verified_by": "catalog-job"}
}
```

`racing_event` records additionally support `venue_aliases` and
`session_vocabulary`.  Updater records are additive and transactional; the
`catalog_import_runs` table provides local diagnostics without storing source
credentials or raw provider stream URLs.
