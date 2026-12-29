# isfdb-adapter

A small JSON API that fronts a self-hosted mirror of the [Internet Speculative
Fiction Database](https://www.isfdb.org/) (ISFDB) — deep bibliographic data
for SFF, especially older, small-press, and non-US editions that Open
Library, Google Books, and Hardcover often don't carry at all.

This exists because **ISFDB has no public API.** The site is behind
Cloudflare, and the only distribution of its data is a weekly MySQL dump.
ISFDB publishes each week's dump to a shared, publicly-viewable Google
Drive folder; `refresh.py` handles the whole pipeline — find the current
week's file in that folder, download, import — so you always have a
local, queryable mirror. `adapter.py` is the API layer in front of it.

It was built as the backend for [Librarium](https://github.com/FireBall1725/librarium-api)'s
ISFDB metadata provider (see that PR for the client side), but the API is
generic enough to use from anything else that wants ISFDB data.

## Architecture

```
ISFDB Backups Drive folder (public) ──weekly──▶ refresh.py ──imports──▶ MariaDB ◀──queries── adapter.py ──JSON──▶ your app
```

- **`refresh.py`** — lists ISFDB's shared "Backups" Google Drive folder
  (public, no login needed) for the current week's dump, downloads it
  (`gdown`), extracts and filters it down to the tables this adapter
  actually needs (~50% smaller import), and atomically swaps it into the
  live database via `RENAME TABLE` — a failed or interrupted refresh leaves
  last week's data live, never a half-imported DB. Run it on a schedule
  (cron, a Kubernetes CronJob, whatever you've got); see
  `docker-compose.yml` for a manual/cron invocation.
  This used to go via the ISFDB wiki's login-gated downloads page instead
  (`cloudscraper` handling Cloudflare's JS challenge, then a form POST for
  the wiki login) — that broke when Cloudflare's protection started
  blocking `cloudscraper` too. ISFDB shared the Drive folder directly as
  the replacement. ISFDB moves that folder now and then; when the
  configured one has no dump newer than 14 days (or can't be listed),
  `refresh.py` reads ISFDB's [backups page](https://isfdb.blogspot.com/p/backups.html),
  which links to the current folder, and follows it if it has moved.
- **`adapter.py`** — a FastAPI app that queries the mirror and returns JSON
  shaped for easy consumption (ISBN-10/13 normalization, MySQL's zero-date
  quirks cleaned up, FULLTEXT-indexed search instead of `LIKE '%...%'` full
  scans). Stateless, safe to run multiple replicas.

## Quickstart

```sh
cp .env.example .env   # fill in MARIADB_ROOT_PASSWORD
docker compose up -d db adapter
docker compose --profile refresh run --rm refresh   # first import — takes ~20-25 minutes
curl http://localhost:8080/isbn/0441172717
```

The database is empty until you run `refresh` at least once. After that,
put `refresh` on a schedule (weekly is enough — ISFDB's own backup is
weekly) via host cron, a systemd timer, or a Kubernetes CronJob if you're
running this in a cluster instead.

### Environment variables

| Variable | Used by | Required | Notes |
|---|---|---|---|
| `MARIADB_ROOT_PASSWORD` | both | yes | |
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_NAME` | both | no | default to `db` / `3306` / `root` / `isfdb` |

## API

All endpoints return `404` for "not found" and `503` on a database error
(e.g. mid-refresh). Book-length works only (`NOVEL`, `COLLECTION`,
`OMNIBUS`, `CHAPBOOK`, `ANTHOLOGY`, `NONFICTION`) — short fiction, essays,
interior art and magazine issues aren't included, except that magazines have
endpoints of their own (`/magazines/...`) and an issue's ISBN is recognised.

### `GET /health`

Liveness/readiness check. `{"status": "ok"}`.

### `GET /isbn/{isbn}`

Look up a single edition by ISBN-10 or ISBN-13. Hyphens, spaces and
anything else that isn't a digit or `X` are ignored; an `{isbn}` with none
left (`/isbn/notanisbn`) is a `404`, here and on `/isbn/{isbn}/editions`.

```
curl http://localhost:8080/isbn/0441172717
```
```json
{
  "provider": "isfdb", "provider_display": "ISFDB",
  "title": "Dune", "subtitle": "", "authors": ["Frank Herbert"],
  "cover_artists": ["John Schoenherr"],
  "publisher": "Ace Books", "publish_date": "2010",
  "isbn_10": "0441172717", "isbn_13": "9780441172719",
  "description": "", "cover_url": "", "language": "eng", "page_count": 883,
  "categories": []
}
```

`cover_artists` is genuinely per-publication (ISFDB credits cover art via its
own `COVERART`-typed title linked to this exact printing, distinct from the
work's own author(s)) — `[]` when ISFDB has no cover-art credit on file for
this printing, not when there's simply no cover.

Note the caveat this adapter can't fully solve: ISFDB sometimes reuses one
ISBN across several distinct print runs of the same book (a UK paperback
publisher reprinting years apart under the original ISBN is common). This
endpoint returns *some* matching edition, not necessarily the one you meant
— if you need a specific printing, use `/search` instead, which returns
every edition separately, and pick the right one from title/publisher/year.

Every printing result carries `_isfdb_pub_type` (`NOVEL`, `MAGAZINE`, ...).
Some magazines have ISBNs: for an issue of one, `magazine` is the magazine it
belongs to, `{"id": 40411, "name": "Shoreline of Infinity"}`, the id
`/magazines/{id}/issues` takes. It's `null` for a book.

### `GET /isbn/{isbn}/editions`

Every publication of the same work as this ISBN, whatever their own ISBN —
the book's full printing list. When the ISBN's title is a *variant* in
ISFDB (a reissue under another title or credit — Gollancz's SF Masterworks
editions often are), the list covers the whole family: the parent title and
its other variants **in the same language**, so translations stay out. 404
with `"isbn found but not linked to a book-type title"` for magazines,
which have no book-type title.

### `GET /pubseries/{id}`

A publisher's branded line — ISFDB's *publication series* (The Women's
Press Science Fiction, SF Masterworks), not the title's story series — and
every printing in it, numbered ones in number order, then the rest by date:
`{"id": 579, "name": "...", "publications": [ <same shape as /isbn> ]}`.
Every printing result now also carries `pub_series`, `pub_series_num` and
`_isfdb_pub_series_id` (empty / null when the printing isn't in a line).
It also names the title's story series: `series` (The Snow Queen Cycle)
beside `_isfdb_series_id` and `_isfdb_series_num` (empty / null when the
title isn't in one). A variant title with no series of its own (a pen name, a
retitling) gives its main title's, a translation included, named in English where ISFDB
has that (Remembrance of Earth's Past, not 三体系列 / Santi / …). A novella
published as a book gives the novella's: ISFDB files the text
(SHORTFICTION) in the series, not the book (CHAPBOOK).
`_isfdb_author_ids` lists each of `authors`' ISFDB author ids, in the same
order.

### `GET /search?q=&limit=20&editions_per_title=10`

Freetext title/author search. Title and author are matched independently
(natural-language relevance, not a strict AND — a query like "camp
concentration disch" matches on title words and the author's surname
separately) and scored per matched *title* (work), then every edition of
each matched title is returned — up to `editions_per_title` each, ordered
by known publish year, capped overall at `limit` results. Returns the same
shape as `/isbn/{isbn}`, one object per edition.

```
curl "http://localhost:8080/search?q=dune"
```

### `GET /series/search?q=&limit=20`

```json
[{
  "provider": "isfdb", "provider_display": "ISFDB",
  "name": "Dune", "description": "", "total_count": 6, "is_complete": false,
  "cover_url": "", "external_id": "63762", "external_source": "isfdb",
  "status": "", "original_language": "", "publication_year": null,
  "demographic": "", "genres": [],
  "url": "https://www.isfdb.org/cgi-bin/pl.cgi?63762"
}]
```

### `GET /series/{series_id}/volumes`

Ordered volume list for a series (by series position, falling back to
copyright date for unpositioned entries). `404` if the series doesn't
exist or has no book-length entries.

```json
[{"position": 1.0, "title": "Dune", "release_date": "1965", "cover_url": "https://...", "external_id": "2036"}]
```

Each volume names its `type` (`NOVEL`, `OMNIBUS`, …) and the `series_id` it's
filed in. `?nested=true` adds the volumes of every series inside this one, at
any depth: ISFDB files a title in one series only, so Vorkosigan Universe
(241) on its own is a few companions and omnibuses, and with `nested` is the
whole saga. It also adds the English books that are there through another
record: a translation of a title in the series, and a novella's own book.
`main_title_id` is the title a volume is a variant or translation of, or null.
Positions are each volume's number in its own series.

### `POST /series/parents`

```json
{ "ids": [628, 7223] }
```

The given series and every series they sit inside, up to the top, each once:

```json
{ "series": [
  { "id": 241, "name": "Vorkosigan Universe", "parent_id": null, "parent_position": null },
  { "id": 628, "name": "Cordelia Vorkosigan", "parent_id": 241, "parent_position": null }
] }
```

`parent_position` is the series' number within its parent, `null` when ISFDB
doesn't give one. Ids it doesn't know are left out.

### `GET /magazines/search?q=&limit=20`

Magazines and fanzines by name, exact names first, then the longest runs:

```json
[{"id": 9094, "name": "Analog", "parent": {"id": 20473, "name": "Astounding/Analog"},
  "publication_count": 582, "first_year": 1972, "last_year": 2026}]
```

ISFDB files a magazine as a series, and one that changed its name as several,
under a shared `parent` (`null` when there is none).

### `GET /magazines/{id}/issues`

Every publication of the magazine, oldest first and undated last. A publication
is one printing of an issue, so an issue sold both in print and as an ebook
appears twice. `404` if the series doesn't exist or isn't a magazine.

```json
{"id": 25495, "name": "Interzone", "publications": [
  {"id": 1, "title": "Interzone, January-February 2013", "date": "2013-01",
   "type": "MAGAZINE", "binding": "tp", "publisher": "TTA Press", "price": "",
   "page_count": 96, "isbn": "", "catalog_id": "", "cover_url": "",
   "cover_artists": [], "note": "#244 ..."}]}
```

ISFDB has no field for an issue's number. It's usually in `note`, as free text
with HTML ("#94 ...", "Volume 29, Number 5"), which is passed on unread.

### `GET /authors/search?q=&limit=20`

```json
[{"external_id": "1234", "name": "Frank Herbert", "bio": "", "photo_url": ""}]
```

### `GET /authors/{author_id}`

Full author profile: bio (from ISFDB's own author note, if any),
pseudonym cross-references, and a bibliography with one representative
edition's ISBN/cover per work. `?works=false` returns `"works": []` and
skips the bibliography, which costs one query per title (~27s for a
prolific author) — for callers that only need the profile, e.g. the
living/dead check. `pseudonyms` are the other names this author's work
appears under (Catherine Webb: Claire North, Kate Griffin);
`pseudonym_of` the authors this name belongs to (Claire North: Catherine
Webb; James S. A. Corey: Daniel Abraham, Ty Franck).

```json
{
  "provider": "isfdb", "external_id": "1234", "name": "Frank Herbert",
  "legal_name": "", "bio": "...",
  "born_date": "1920-10-08", "died_date": "1986-02-11",
  "nationality": "", "photo_url": "",
  "pseudonym_ids": [],
  "pseudonyms": [{"id": "…", "name": "…"}],
  "pseudonym_of": [{"id": "…", "name": "…"}],
  "works": [{"title": "Dune", "isbn_13": "...", "isbn_10": "...", "publish_year": 1965, "cover_url": "..."}]
}
```

## A note on dates

ISFDB stores partial/unknown dates as e.g. `"1973-00-00"` (year known,
month/day not) or `"0000-00-00"` (nothing known) — not valid ISO 8601 and
not something most consumers expect. This adapter normalizes them before
returning: `"1973-00-00"` → `"1973"`, `"1974-09-00"` → `"1974-09"`, full
dates pass through unchanged, and the placeholder years ISFDB uses for
"unknown" (`0000`, `8888`) come back as an empty string rather than a
literal year. If you're consuming this API, expect `publish_date` /
`born_date` / `died_date` to be a bare year, `YYYY-MM`, a full `YYYY-MM-DD`,
or `""` — never ISFDB's raw zero-padded form.

## ISFDB's data

The weekly backup is provided by the ISFDB project for non-commercial use;
check [isfdb.org](https://www.isfdb.org/wiki/index.php/ISFDB:Policy) for
their current terms before relying on this for anything beyond personal
use, and consider contributing back to ISFDB itself if you find gaps in
its data — it's a volunteer-maintained wiki.

## License

AGPL-3.0 — see [LICENSE](LICENSE). If you run a modified version of this
adapter as a network service, the AGPL requires you to make your modified
source available to users of that service.

### `GET /isbn/middle/{digits}`

Printings whose ISBN-10 has the five `digits` as digits 5–9 (or the same
in a 978 ISBN-13) — what a US mass-market paperback's 5-digit UPC add-on
encodes; the UPC itself names only the publisher and cover price. All
2,000 English-group prefixes (0000–1999) are tried through the ISBN index.
`?limit=` (default 100).

### `GET /titles/{id}`

A title's main (parent) title — ISFDB's canonical one, generally the title
of first publication — and every variant of it (retitlings, other
credits, translations, each with its language): `{id, title, type, main:
{id, title, language, type, year, length, authors: [{id, name}],
author_aliases: [{id, name, of: [author id]}]}, variants: [{id, title,
language}]}`. `authors` are the main title's credited authors;
`author_aliases` the other names its variants are credited under
(pseudonyms, misprints), each with the main authors it's a pseudonym of.
`main.awards` lists the awards it won or was shortlisted for under any of
its titles: `[{award, award_id, category, category_id, year, status}]`.
404 if no such title.

### `GET /titles/{id}/editions`

Every publication of the title and its same-language variant family, as
`/isbn/{isbn}/editions` returns them — entered by title id rather than an
ISBN that may belong to another title. 404 if no such title.

### `GET /isbn/addon/{digits}`

Printings a US mass-market paperback's 5-digit UPC add-on can identify.
Publishers use one of two conventions: ISBN-10 digits 5–9 (Tor:
0-8125-5010-2 → 55010), or the ISBN's title part zero-padded (DAW:
0-88677-299-0 → 00299), its length fixed by the publisher code's ISBN
range. Both sets of candidate ISBNs (ISBN-10 and 978 ISBN-13) are looked up
through the pub_isbn index, in chunks. Supersedes `/isbn/middle`.
`?limit=` (default 100).

### `GET /awards`

Every award ISFDB records with its categories: `[{id, code, name,
short_name, poll, non_genre, categories: [{id, name, entries}]}]`.

### `GET /awards/categories/{id}`

One award category's entries over every year: `{id, name, award: {id,
name}, entries: [{year, level, status, title, author, title_id,
main_title_id, type}]}`. `status` is `winner` (ISFDB award_level 1),
`shortlisted` (2–70) or null (71+: "no award", withdrawn, not on ballot).
`title_id` is null when ISFDB doesn't link the entry to a title.
