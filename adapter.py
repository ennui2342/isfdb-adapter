# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Mark Cheverton

"""ISFDB mirror adapter — thin JSON API in front of a local ISFDB MySQL/MariaDB
mirror. Originally built as the backend for Librarium's ISFDB metadata
provider, but generic enough for any consumer that wants ISFDB data.

Endpoints:
  GET /isbn/{isbn}                book lookup by ISBN-10 or ISBN-13 (most
                                   recent printing sharing the ISBN, if
                                   more than one); ?all=true returns every
                                   matching printing instead of just one
  GET /isbn/{isbn}/editions       every publication of the same work as
                                   this ISBN, regardless of their own ISBN
  GET /search?q=                  freetext title/author search
  GET /series/search?q=           freetext series-name search
  GET /series/{series_id}/volumes ordered per-volume list for a series
                                   (?nested=true: and those inside it)
  POST /series/parents            the series that series sit inside
  GET /pubseries/{id}             a publisher's line (ISFDB publication
                                   series) and every printing in it
  GET /magazines/search?q=        magazines by name
  GET /magazines/{series_id}/issues  every printing of every issue
  GET /authors/search?q=          freetext author-name search
  GET /authors/{author_id}        full author profile + bibliography
  GET /health                     liveness/readiness

"Book-like" title types (excludes short fiction, essays, art, reviews, etc.):
"""
import html
import os
import re
from contextlib import contextmanager

import pymysql
import pymysql.cursors
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="isfdb-adapter")

DB_HOST = os.environ.get("DB_HOST", "isfdb-db")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "root")
DB_PASSWORD = os.environ.get("MARIADB_ROOT_PASSWORD", "")
DB_NAME = os.environ.get("DB_NAME", "isfdb")

# Book-length title types. ANTHOLOGY and NONFICTION are books too — leaving
# them out meant an anthology's ISBN came back with no title id, its
# printings couldn't be listed, and search never found it (opsimath,
# Continuum 4, 2026-11-08). MAGAZINE/FANZINE issues are periodicals, not
# books, and stay out: they have endpoints of their own (/magazines/...).
BOOK_TTYPES = ("NOVEL", "COLLECTION", "OMNIBUS", "CHAPBOOK", "ANTHOLOGY", "NONFICTION")

# How ISFDB holds a magazine: each issue is a publication of one of these
# types, and its title record is of type EDITOR, a year of an editor's work
# ("Interzone - 1985") shared by that year's issues. The magazine itself is
# the EDITOR records' series.
MAGAZINE_CTYPES = ("MAGAZINE", "FANZINE")

_ISBN_CLEAN_RE = re.compile(r"[^0-9Xx]")


@contextmanager
def db():
    conn = pymysql.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
    )
    try:
        yield conn
    finally:
        conn.close()


def clean_isbn(raw: str) -> str:
    return _ISBN_CLEAN_RE.sub("", raw).upper()


def isbn10_to_13(isbn10: str) -> str | None:
    if len(isbn10) != 10:
        return None
    core = "978" + isbn10[:9]
    total = sum((1 if i % 2 == 0 else 3) * int(d) for i, d in enumerate(core))
    check = (10 - (total % 10)) % 10
    return core + str(check)


def isbn13_to_10(isbn13: str) -> str | None:
    if len(isbn13) != 13 or not isbn13.startswith("978"):
        return None
    core = isbn13[3:12]
    total = sum((10 - i) * int(d) for i, d in enumerate(core))
    check = (11 - (total % 11)) % 11
    check_char = "X" if check == 10 else str(check)
    return core + check_char


def isbn_candidates(raw: str) -> list[str]:
    cleaned = clean_isbn(raw)
    # Nothing ISBN-like left: "notanisbn" cleans to "", and pub_isbn = ''
    # matches every pub without an ISBN, so /isbn/notanisbn returned
    # Generation Star Wars (found smoke-testing a rollout, 2026-12-05).
    if not cleaned:
        raise HTTPException(status_code=404, detail="isbn not found")
    candidates = [cleaned]
    if len(cleaned) == 10:
        c13 = isbn10_to_13(cleaned)
        if c13:
            candidates.append(c13)
    elif len(cleaned) == 13:
        c10 = isbn13_to_10(cleaned)
        if c10:
            candidates.append(c10)
    return candidates


def date_str(value) -> str:
    """ISFDB stores partial/zero dates ("1973-00-00", "0000-00-00") that
    MySQL can't represent as a real date; PyMySQL falls back to returning
    the raw string for those instead of raising.

    Normalize month/day "00" (ISFDB's "unknown" placeholder) down to
    whatever precision is actually known — "1973-00-00" -> "1973",
    "1974-09-00" -> "1974-09" — rather than passing it through raw.
    Librarium's date parser doesn't recognize ISFDB's zero-padding
    convention and silently drops the whole value to null when it fails
    to parse, discarding even the year we do know (found via a real
    apply: a book's publish date came back empty after refreshing from
    an ISFDB edition whose day/month were unknown).
    """
    if not value:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    s = str(value)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return s
    year, month, day = m.groups()
    if year in ("0000", "8888"):
        return ""
    if month == "00":
        return year
    if day == "00":
        return f"{year}-{month}"
    return s


def date_year(value) -> int | None:
    s = date_str(value)
    if len(s) >= 4 and s[:4].isdigit() and s[:4] != "0000":
        return int(s[:4])
    return None


def parse_page_count(pub_pages: str | None) -> int | None:
    """ISFDB page counts are freetext (e.g. "158", "xii+240", "158+16pp").
    Extract the first plausible integer."""
    if not pub_pages:
        return None
    m = re.search(r"\d+", pub_pages)
    return int(m.group(0)) if m else None


NO_TABLE = 1146  # MariaDB ER_NO_SUCH_TABLE


def pub_series_name(cur, pub_series_id):
    """A publication series' name — or None when the mirror predates
    importing the pub_series table (refresh.py's WANTED_TABLES gained it
    2026-11-08): a deploy that lands before the next re-import must not
    break every result (it 503'd /search once)."""
    try:
        cur.execute("SELECT pub_series_name FROM pub_series WHERE pub_series_id = %s", (pub_series_id,))
    except pymysql.err.ProgrammingError as e:
        if e.args and e.args[0] == NO_TABLE:
            return None
        raise
    row = cur.fetchone()
    return row["pub_series_name"] if row else None


def cached(cache: dict | None, key, fetch):
    """fetch() once per key within one request (`cache` is that request's
    dict; None: no caching). A search returns hundreds of printings, most
    sharing a title, publisher and language — each looked up once rather
    than once per printing (/search took 5-20s, over opsimath's limit,
    2026-11-22)."""
    if cache is None:
        return fetch()
    if key not in cache:
        cache[key] = fetch()
    return cache[key]


# A printing's story series and its number there: its title's own, else its
# main title's. ISFDB keeps the series on the main title record only, and a
# book published under a pen name is a variant of it: Evening's Empires as
# by Paul McAuley (1601050) names no series, its main title by Paul J.
# McAuley (1601052) is The Quiet War #4. The number comes from whichever
# record gave the series, never one from each.
# In whatever language the main title is: The Three-Body Problem is in its
# Chinese original's series. Until 2026-12-29 translations took none, as the
# series can go by its original name; series_name() gives the English one
# where ISFDB has it.
TITLE_SERIES = """
    CASE WHEN t.series_id > 0 THEN t.series_id ELSE main.series_id END AS series_id,
    CASE WHEN t.series_id > 0 THEN t.title_seriesnum ELSE main.title_seriesnum END AS title_seriesnum"""
MAIN_TITLE = "LEFT JOIN titles main ON main.title_id = t.title_parent"


def series_name(title: str | None) -> str:
    """A series' name as an English reader knows it. ISFDB names one from
    another script with its English name last ("三体系列 / Santi /
    Remembrance of Earth's Past"), storing the letters as &#19977;. An
    English name can have a slash too (Neuromancer / Sprawl Trilogy) and is
    left whole; one with no English name keeps its own (Saga o wiedźminie)."""
    name = html.unescape(title or "")
    first, *rest = name.split(" / ")
    return rest[-1] if rest and any(ord(c) > 0xFF and c.isalpha() for c in first) else name


def add_novella_series(cur, rows: list[dict]):
    """A novella published as a book has two title records: a CHAPBOOK, the
    book, and a SHORTFICTION, the text in it. ISFDB files the text in the
    series, never the book, so All Systems Red the book said nothing of The
    Murderbot Diaries. Gives each chapbook in `rows` that names no series
    the one of the text it's named after."""
    books = {r["title_id"]: r for r in rows if r and r["title_ttype"] == "CHAPBOOK" and not r["series_id"]}
    if not books:
        return
    cur.execute(
        """
        SELECT cb.title_id AS book_id, """ + TITLE_SERIES + """
        FROM titles cb
        JOIN pub_content held ON held.title_id = cb.title_id
        JOIN pub_content pc ON pc.pub_id = held.pub_id
        JOIN titles t ON t.title_id = pc.title_id AND t.title_ttype = 'SHORTFICTION' AND t.title_title = cb.title_title
        """ + MAIN_TITLE + """
        WHERE cb.title_id IN %s AND (t.series_id > 0 OR main.series_id > 0)
        ORDER BY t.title_id
        """,
        (sorted(books),),
    )
    found: dict = {}
    for r in cur.fetchall():
        found.setdefault(r["book_id"], r)
    for r in rows:
        if r and r["title_id"] in found and not r["series_id"]:
            r["series_id"] = found[r["title_id"]]["series_id"]
            r["title_seriesnum"] = found[r["title_id"]]["title_seriesnum"]


def book_results(cur, pubs) -> list[dict]:
    """Printings as BookResults, sharing one lookup cache."""
    pubs = list(pubs)
    cache: dict = {}
    prefetch(cur, pubs, cache)
    return [book_result_from_pub(cur, pub, cache) for pub in pubs]


def prefetch(cur, pubs: list[dict], cache: dict):
    """Each printing's own title and cover artists, for all of them in two
    queries rather than two per printing — into `cache`, where
    book_result_from_pub looks first."""
    ids = [p["pub_id"] for p in pubs]
    if not ids:
        return
    ctype = {p["pub_id"]: p.get("pub_ctype") or "" for p in pubs}
    cur.execute(
        """
        SELECT pc.pub_id, t.title_id, t.title_title, t.title_language, """ + TITLE_SERIES + """, t.title_ttype
        FROM pub_content pc
        JOIN titles t ON t.title_id = pc.title_id
        """ + MAIN_TITLE + """
        WHERE pc.pub_id IN %s AND t.title_ttype IN %s
        """,
        (ids, BOOK_TTYPES),
    )
    rows: dict = {}
    contents = cur.fetchall()
    add_novella_series(cur, contents)
    for r in contents:
        rows.setdefault(r["pub_id"], []).append(r)
    for pid in ids:
        # as book_result_from_pub's own query: the title of the printing's
        # own type first, then the lowest id
        found = sorted(rows.get(pid, []), key=lambda r: (r["title_ttype"] != ctype[pid], r["title_id"]))
        cache[("title_row", pid)] = ({k: found[0][k] for k in ("title_id", "title_title", "title_language", "title_ttype", "series_id", "title_seriesnum")}
                                     if found else None)
    cur.execute(
        """
        SELECT pc.pub_id, a.author_canonical
        FROM pub_content pc
        JOIN titles t ON t.title_id = pc.title_id
        JOIN canonical_author ca ON ca.title_id = t.title_id
        JOIN authors a ON a.author_id = ca.author_id
        WHERE pc.pub_id IN %s AND t.title_ttype = 'COVERART'
        """,
        (ids,),
    )
    artists: dict = {pid: [] for pid in ids}
    for r in cur.fetchall():
        artists[r["pub_id"]].append(r["author_canonical"])
    for pid in ids:
        cache[("cover_artists", pid)] = artists[pid]


def book_result_from_pub(cur, pub: dict, cache: dict | None = None) -> dict:
    """Build a BookResult-shaped dict from a pubs row (+ its title/authors).
    Pass one `cache` dict across the printings of one response."""
    # The publication's own title: an omnibus printing's contents are the
    # OMNIBUS title and each novel in it, all book-length, so the title of
    # the printing's own type (pub_ctype) comes first — before 2026-11-13
    # this took whichever came back first, and Live Robots' printing was
    # credited to Wetware, one of the two novels in it.
    def own_title():
        cur.execute(
            """
            SELECT t.title_id, t.title_title, t.title_language, t.title_ttype, """ + TITLE_SERIES + """
            FROM pub_content pc
            JOIN titles t ON t.title_id = pc.title_id
            """ + MAIN_TITLE + """
            WHERE pc.pub_id = %s AND t.title_ttype IN %s
            ORDER BY t.title_ttype = %s DESC, t.title_id
            LIMIT 1
            """,
            (pub["pub_id"], BOOK_TTYPES, pub.get("pub_ctype") or ""),
        )
        row = cur.fetchone()
        add_novella_series(cur, [row])
        return row
    title_row = cached(cache, ("title_row", pub["pub_id"]), own_title)

    # Authors with their ISFDB ids (parallel lists), so a consumer can tie
    # its own author records to ISFDB's through the books, not by name.
    authors: list[str] = []
    author_ids: list[int] = []
    if title_row:
        def title_authors():
            cur.execute(
                """
                SELECT a.author_id, a.author_canonical
                FROM canonical_author ca
                JOIN authors a ON a.author_id = ca.author_id
                WHERE ca.title_id = %s
                """,
                (title_row["title_id"],),
            )
            return cur.fetchall()
        rows = cached(cache, ("title_authors", title_row["title_id"]), title_authors)
        authors, author_ids = [r["author_canonical"] for r in rows], [r["author_id"] for r in rows]
    if not authors:
        cur.execute(
            """
            SELECT a.author_id, a.author_canonical
            FROM pub_authors pa
            JOIN authors a ON a.author_id = pa.author_id
            WHERE pa.pub_id = %s
            """,
            (pub["pub_id"],),
        )
        rows = cur.fetchall()
        authors, author_ids = [r["author_canonical"] for r in rows], [r["author_id"] for r in rows]

    # Cover art credit, genuinely edition-level (unlike everything else
    # here, which comes off the shared title record): ISFDB tracks it as
    # its own COVERART title linked to this exact publication via
    # pub_content, with its own canonical_author(s) — a printing can be
    # re-illustrated on reissue while the underlying NOVEL title (and its
    # authors, above) stays the same.
    def pub_cover_artists():
        cur.execute(
            """
            SELECT a.author_canonical
            FROM pub_content pc
            JOIN titles t ON t.title_id = pc.title_id
            JOIN canonical_author ca ON ca.title_id = t.title_id
            JOIN authors a ON a.author_id = ca.author_id
            WHERE pc.pub_id = %s AND t.title_ttype = 'COVERART'
            """,
            (pub["pub_id"],),
        )
        return [r["author_canonical"] for r in cur.fetchall()]
    cover_artists = cached(cache, ("cover_artists", pub["pub_id"]), pub_cover_artists)

    language = None
    if title_row and title_row.get("title_language"):
        def lang():
            cur.execute("SELECT lang_code FROM languages WHERE lang_id = %s", (title_row["title_language"],))
            lrow = cur.fetchone()
            return lrow["lang_code"] if lrow else None
        language = cached(cache, ("language", title_row["title_language"]), lang)

    publisher = None
    if pub.get("publisher_id"):
        def publisher_name():
            cur.execute("SELECT publisher_name FROM publishers WHERE publisher_id = %s", (pub["publisher_id"],))
            prow = cur.fetchone()
            return prow["publisher_name"] if prow else None
        publisher = cached(cache, ("publisher", pub["publisher_id"]), publisher_name)

    # The publisher's branded line this printing belongs to — ISFDB's
    # *publication series* (The Women's Press Science Fiction, SF
    # Masterworks), distinct from the title's story series above and from
    # the publisher itself — with the printing's number in the line.
    pub_series = (cached(cache, ("pub_series", pub["pub_series_id"]), lambda: pub_series_name(cur, pub["pub_series_id"]))
                  if pub.get("pub_series_id") else None)

    # The title's story series by name (The Snow Queen Cycle), beside its
    # id and number below — so a consumer can file the book in the series
    # without a further call.
    story_series = ""
    if title_row and title_row.get("series_id"):
        def series_title():
            cur.execute("SELECT series_title FROM series WHERE series_id = %s", (title_row["series_id"],))
            srow = cur.fetchone()
            return series_name(srow["series_title"]) if srow else ""
        story_series = cached(cache, ("series", title_row["series_id"]), series_title)

    # A magazine issue with an ISBN (Shoreline of Infinity) isn't a book: say
    # which magazine it's an issue of, so a consumer can file it there.
    magazine = magazine_of_pub(cur, pub["pub_id"]) if pub.get("pub_ctype") in MAGAZINE_CTYPES else None

    isbn = clean_isbn(pub.get("pub_isbn") or "")
    isbn10 = isbn13 = None
    if len(isbn) == 10:
        isbn10 = isbn
        isbn13 = isbn10_to_13(isbn)
    elif len(isbn) == 13:
        isbn13 = isbn
        isbn10 = isbn13_to_10(isbn)

    return {
        "provider": "isfdb",
        "provider_display": "ISFDB",
        "title": (title_row or {}).get("title_title") or pub.get("pub_title") or "",
        "subtitle": "",
        "authors": authors,
        "_isfdb_author_ids": author_ids,
        "cover_artists": cover_artists,
        "publisher": publisher or "",
        "publish_date": date_str(pub.get("pub_year")),
        "isbn_10": isbn10 or "",
        "isbn_13": isbn13 or "",
        "description": "",
        "cover_url": pub.get("pub_frontimage") or "",
        "language": language or "",
        "page_count": parse_page_count(pub.get("pub_pages")),
        "categories": [],
        # Raw ISFDB pub_ptype ("hc", "tp", "pb", "ebook", "audio CD", ...) —
        # consumers map this to their own format/binding vocabulary rather
        # than the adapter guessing at a canonical mapping that's really
        # Librarium-specific (see librarium-api's mapISFDBBinding).
        "binding": pub.get("pub_ptype") or "",
        # extras, not part of Librarium's BookResult but useful for debugging
        "_isfdb_pub_id": pub["pub_id"],
        "_isfdb_title_id": (title_row or {}).get("title_id"),
        "_isfdb_series_id": (title_row or {}).get("series_id"),
        "_isfdb_series_num": (title_row or {}).get("title_seriesnum"),
        "series": story_series,
        "pub_series": pub_series or "",
        "pub_series_num": (pub.get("pub_series_num") or "").strip(),
        "_isfdb_pub_series_id": pub.get("pub_series_id") or None,
        "_isfdb_pub_type": pub.get("pub_ctype") or "",
        "magazine": magazine,
    }


def magazine_of_pub(cur, pub_id) -> dict | None:
    """The magazine an issue belongs to; None when ISFDB files it in none."""
    cur.execute(
        """
        SELECT s.series_id, s.series_title FROM pub_content pc
        JOIN titles t ON t.title_id = pc.title_id
        LEFT JOIN titles main ON main.title_id = t.title_parent
            AND (main.title_language = t.title_language OR main.title_language IS NULL OR t.title_language IS NULL)
        JOIN series s ON s.series_id = CASE WHEN t.series_id > 0 THEN t.series_id ELSE main.series_id END
        WHERE pc.pub_id = %s AND t.title_ttype = 'EDITOR'
        ORDER BY t.title_id LIMIT 1
        """,
        (pub_id,),
    )
    row = cur.fetchone()
    return {"id": row["series_id"], "name": row["series_title"]} if row else None


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/isbn/{isbn}")
def lookup_isbn(isbn: str, all: bool = False):
    # Query pub_isbn directly (unwrapped) so MySQL can use its existing
    # index. An earlier version wrapped it in REPLACE(REPLACE(...)) to
    # tolerate hyphens/spaces "just in case" — that defensive wrapping
    # disables the index and forces a full ~950K-row scan on every lookup
    # (took 2.5+ minutes cold in production). ISFDB's pub_isbn is verified
    # clean (checked: 0 of 664044 non-empty values contain a hyphen or
    # space), so candidates are normalized client-side instead.
    #
    # An ISBN isn't always unique to one pub: confirmed against real data
    # (2026-08-10) that 28,102 of 626,332 distinct pub_isbn values in the
    # mirror belong to more than one pub — and for opsimath's own library
    # specifically, 565 of 1,493 ISBNs matched at all (~38%) hit this,
    # skewed high by how often vintage mass-market SF gets reprinted under
    # the same ISBN. Default behavior (all=False, unchanged from before
    # this comment — librarium's own existing integration depends on this
    # single-object shape) picks the most recent printing sharing the
    # ISBN, same as always. `all=True` is additive: returns every
    # candidate instead, so a caller that already has its own signal for
    # which specific printing it means (e.g. a previously-recorded
    # publish year) can pick the right one itself rather than trusting a
    # blind "latest wins" default — see opsimath's Enrichment::IsfdbEditionEnricher.
    candidates = isbn_candidates(isbn)
    with db() as conn, conn.cursor() as cur:
        placeholders = ", ".join(["%s"] * len(candidates))
        if all:
            cur.execute(
                f"SELECT * FROM pubs WHERE pub_isbn IN ({placeholders}) "
                f"ORDER BY pub_year DESC",
                candidates,
            )
            pubs = cur.fetchall()
            if not pubs:
                raise HTTPException(status_code=404, detail="isbn not found")
            return book_results(cur, pubs)

        cur.execute(
            f"SELECT * FROM pubs WHERE pub_isbn IN ({placeholders}) "
            f"ORDER BY pub_year DESC LIMIT 1",
            candidates,
        )
        pub = cur.fetchone()
        if not pub:
            raise HTTPException(status_code=404, detail="isbn not found")
        return book_result_from_pub(cur, pub)


def title_family(cur, title_ids):
    """The given titles plus their variant family, in the same language.

    ISFDB records a book reissued under a different title, author credit or
    edition (Gollancz's SF Masterworks *The Lathe of Heaven*, title 1765551)
    as a *variant* of a parent title (7661), and hangs each printing off
    whichever of the two it carries. Following only the ISBN's own title
    returned the 10 Masterworks printings and none of the parent's 39 — no
    Avon or Panther paperbacks. So: each title's root (its parent, or
    itself), then every book-type title under that root in the starting
    title's language — a translation is a variant too, and an English ISBN
    shouldn't bring back German printings (nor a German one English).
    """
    placeholders = ", ".join(["%s"] * len(title_ids))
    cur.execute(
        f"""
        SELECT title_id, IF(title_parent > 0, title_parent, title_id) AS root, title_language
        FROM titles WHERE title_id IN ({placeholders})
        """,
        title_ids,
    )
    family = set(title_ids)
    for start in cur.fetchall():
        cur.execute(
            """
            SELECT title_id FROM titles
            WHERE (title_id = %s OR title_parent = %s) AND title_ttype IN %s AND title_language <=> %s
            """,
            (start["root"], start["root"], BOOK_TTYPES, start["title_language"]),
        )
        family.update(r["title_id"] for r in cur.fetchall())
    return sorted(family)


def isbn10_check_digit(first9: str) -> str:
    total = sum((10 - i) * int(d) for i, d in enumerate(first9))
    check = (11 - total % 11) % 11
    return "X" if check == 10 else str(check)


@app.get("/isbn/middle/{digits}")
def isbns_with_middle(digits: str, limit: int = 100):
    """Printings whose ISBN-10 has `digits` as digits 5-9: what a US
    mass-market paperback's 5-digit UPC add-on encodes. (Its UPC itself
    names only the publisher and cover price, shared by every book at that
    price.) English-language ISBNs start with group 0 or 1, so there are
    only 2,000 possible 4-digit prefixes: every complete ISBN-10 and its
    978 ISBN-13 is built here and looked up through the pub_isbn index
    (a pattern match on the middle digits would scan every row)."""
    if not re.fullmatch(r"\d{5}", digits):
        raise HTTPException(status_code=400, detail="five digits expected")
    candidates = []
    for prefix in range(2000):
        first9 = f"{prefix:04d}{digits}"
        isbn10 = first9 + isbn10_check_digit(first9)
        candidates += [isbn10, isbn10_to_13(isbn10)]
    with db() as conn, conn.cursor() as cur:
        placeholders = ",".join(["%s"] * len(candidates))
        cur.execute(f"SELECT * FROM pubs WHERE pub_isbn IN ({placeholders}) LIMIT %s", (*candidates, limit))
        return book_results(cur, cur.fetchall())


# English-group ISBN-10 publisher ranges (group digit, low, high, code
# length): a publisher's code length is fixed by its range, so the title
# part is what's left of the nine digits.
ENGLISH_PUBLISHER_RANGES = [
    ("0", 200, 699, 3), ("0", 7000, 8499, 4), ("0", 85000, 89999, 5),
    ("1", 100, 399, 3), ("1", 4000, 5499, 4),
]


def addon_isbn10s(digits: str) -> list[str]:
    """Every ISBN-10 a US mass-market UPC add-on can stand for. Publishers
    use one of two conventions: the add-on is ISBN digits 5-9 (Tor,
    0-8125-5010-2: 55010), or the ISBN's title part zero-padded to five
    digits (DAW, 0-88677-299-0: 00299) — the title part's length fixed by
    the publisher code's range."""
    out = []
    for prefix in range(2000):  # digits 5-9, any English-group 4-digit start
        first9 = f"{prefix:04d}{digits}"
        out.append(first9 + isbn10_check_digit(first9))
    for group, low, high, code_len in ENGLISH_PUBLISHER_RANGES:
        title_len = 9 - 1 - code_len
        if title_len > 5 or digits[: 5 - title_len].strip("0"):
            continue
        title = digits[5 - title_len:]
        for code in range(low, high + 1):
            first9 = f"{group}{code:0{code_len}d}{title}"
            out.append(first9 + isbn10_check_digit(first9))
    return list(dict.fromkeys(out))


@app.get("/isbn/addon/{digits}")
def isbns_for_addon(digits: str, limit: int = 100):
    """Printings a US mass-market UPC add-on can identify (addon_isbn10s),
    looked up through the pub_isbn index — supersedes /isbn/middle, which
    assumed a 3-digit publisher code."""
    if not re.fullmatch(r"\d{5}", digits):
        raise HTTPException(status_code=400, detail="five digits expected")
    isbn10s = addon_isbn10s(digits)
    candidates = isbn10s + [isbn10_to_13(i) for i in isbn10s]
    with db() as conn, conn.cursor() as cur:
        rows = []
        for i in range(0, len(candidates), 5000):
            chunk = candidates[i : i + 5000]
            placeholders = ",".join(["%s"] * len(chunk))
            cur.execute(f"SELECT * FROM pubs WHERE pub_isbn IN ({placeholders})", chunk)
            rows += cur.fetchall()
            if len(rows) >= limit:
                break
        return book_results(cur, rows[:limit])


@app.get("/isbn/{isbn}/editions")
def lookup_isbn_editions(isbn: str):
    """Given an ISBN, resolve it to its title(s) (a reused ISBN can
    legitimately belong to more than one — no assumption made here that
    it's exactly one) and return every publication under all of them —
    i.e. every other edition/printing/ISBN of the same work, not just
    ones sharing this exact ISBN. Distinct from `?all=true` above: that
    stays scoped to "other pubs with this same ISBN" (the reused-ISBN
    case), this is "every pub of the same title regardless of its own
    ISBN" — the broader candidate set a caller matching by something
    other than ISBN (e.g. a cover image) actually needs. Same per-title
    query /search already uses per matched title, just entered via a
    known ISBN instead of a fuzzy text match — exact and index-backed,
    not a FULLTEXT score to compute.

    A variant title brings its family: the parent and its other
    same-language variants (see title_family).
    """
    candidates = isbn_candidates(isbn)
    with db() as conn, conn.cursor() as cur:
        placeholders = ", ".join(["%s"] * len(candidates))
        cur.execute(f"SELECT pub_id FROM pubs WHERE pub_isbn IN ({placeholders})", candidates)
        pub_ids = [r["pub_id"] for r in cur.fetchall()]
        if not pub_ids:
            raise HTTPException(status_code=404, detail="isbn not found")

        pub_placeholders = ", ".join(["%s"] * len(pub_ids))
        cur.execute(
            f"""
            SELECT DISTINCT t.title_id FROM pub_content pc
            JOIN titles t ON t.title_id = pc.title_id
            WHERE pc.pub_id IN ({pub_placeholders}) AND t.title_ttype IN %s
            """,
            (*pub_ids, BOOK_TTYPES),
        )
        title_ids = [r["title_id"] for r in cur.fetchall()]
        if not title_ids:
            raise HTTPException(status_code=404, detail="isbn found but not linked to a book-type title")

        title_ids = title_family(cur, title_ids)
        title_placeholders = ", ".join(["%s"] * len(title_ids))
        cur.execute(
            f"""
            SELECT DISTINCT p.* FROM pub_content pc
            JOIN pubs p ON p.pub_id = pc.pub_id
            WHERE pc.title_id IN ({title_placeholders})
            ORDER BY (p.pub_year IS NULL OR p.pub_year IN ('0000-00-00', '8888-00-00')) ASC, p.pub_year ASC
            """,
            title_ids,
        )
        pubs = cur.fetchall()
        return book_results(cur, pubs)


@app.get("/titles/{title_id}/editions")
def title_editions(title_id: int):
    """Every publication of a title and its same-language variant family
    (title_family) — /isbn/{isbn}/editions entered by a known title id
    instead of an ISBN. A consumer that already knows which title a book is
    needs this: the only ISBN it has can belong to a different title (The
    Midwich Cuckoos' only ISBN was a schools chapbook's, title 172997, so
    the novel's printings, title 7701, were never listed)."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT title_id FROM titles WHERE title_id = %s", (title_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="title not found")
        title_ids = title_family(cur, [title_id])
        placeholders = ", ".join(["%s"] * len(title_ids))
        cur.execute(
            f"""
            SELECT DISTINCT p.* FROM pub_content pc
            JOIN pubs p ON p.pub_id = pc.pub_id
            WHERE pc.title_id IN ({placeholders})
            ORDER BY (p.pub_year IS NULL OR p.pub_year IN ('0000-00-00', '8888-00-00')) ASC, p.pub_year ASC
            """,
            title_ids,
        )
        return book_results(cur, cur.fetchall())


# Words left out of a search's MATCH term when it has others. The server
# indexes every word of 2+ letters, with no stopword list, so that short
# title words count (Vor, It, War — mariadb args, 2026-11-22); but "the"
# then matched 133,000 titles (6s for "The second trip") and authors
# credited as "The Author of …", whose author score put two 1880s
# anonymous books above The Second Trip.
FILLER_WORDS = {"the", "a", "an", "of", "and", "or", "to", "in", "on", "at", "by", "for", "from", "with", "&"}


def match_term(q: str) -> str:
    words = q.split()
    kept = [w for w in words if w.lower().strip(".,:;!?'\"()") not in FILLER_WORDS]
    return " ".join(kept) if kept else q


@app.get("/search")
def search_books(q: str, limit: int = 20, editions_per_title: int = 10):
    """Title/author freetext search.

    Uses MATCH...AGAINST against FULLTEXT indexes (ft_title_title,
    ft_author_canonical — created by refresh.py after each import) rather
    than LIKE '%...%'. A leading-wildcard LIKE can't use any index and does
    a full scan; at ~2.5M rows in `titles` that timed out client-side
    (observed during development — a 20s search took 200+ seconds server
    side before being killed). MATCH...AGAINST returns in well under a
    second on the same data.

    Title and author are matched as two independent NATURAL LANGUAGE MODE
    branches (a query mixes title words and an author surname, e.g. "camp
    concentration disch", and neither field alone contains all of it — a
    strict AND within one column would match nothing). Scores are UNION
    ALL'd and summed per title_id rather than UNION'd and dedup-on-first-seen,
    so a title matching *both* branches (the actual right book) outranks
    titles that only coincidentally match one branch (e.g. other books by
    the same author, or foreign-language editions that share the English
    title string) — without that, we saw an exact double-match (title score
    18.0 + author score 10.8) rank below same-author noise that only ever
    hit the author branch once.

    Each matched title can have many editions in ISFDB (Camp Concentration
    has ~15) — return up to `editions_per_title` of them instead of
    collapsing to a single "earliest" one, so the specific edition a user
    owns has a chance of showing up. Editions with an unknown/placeholder
    ISFDB date ("0000-00-00", "8888-00-00") sort last rather than first.
    """
    if len(q.strip()) < 2:
        raise HTTPException(status_code=400, detail="query too short")
    term = match_term(q.strip())
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT title_id, SUM(score) AS total_score
            FROM (
                (SELECT t.title_id, MATCH(t.title_title) AGAINST(%s IN NATURAL LANGUAGE MODE) AS score
                 FROM titles t
                 WHERE t.title_ttype IN %s AND MATCH(t.title_title) AGAINST(%s IN NATURAL LANGUAGE MODE))
                UNION ALL
                (SELECT t.title_id, MATCH(a.author_canonical) AGAINST(%s IN NATURAL LANGUAGE MODE) AS score
                 FROM titles t
                 JOIN canonical_author ca ON ca.title_id = t.title_id
                 JOIN authors a ON a.author_id = ca.author_id
                 WHERE t.title_ttype IN %s AND MATCH(a.author_canonical) AGAINST(%s IN NATURAL LANGUAGE MODE))
            ) matches
            GROUP BY title_id
            ORDER BY total_score DESC, title_id
            LIMIT %s
            """,
            (term, BOOK_TTYPES, term, term, BOOK_TTYPES, term, limit),
        )
        title_ids = [r["title_id"] for r in cur.fetchall()]
        pubs: list[dict] = []
        for tid in title_ids:
            if len(pubs) >= limit:
                break
            cur.execute(
                """
                SELECT p.* FROM pub_content pc
                JOIN pubs p ON p.pub_id = pc.pub_id
                WHERE pc.title_id = %s
                ORDER BY (p.pub_year IS NULL OR p.pub_year IN ('0000-00-00', '8888-00-00')) ASC,
                         p.pub_year ASC
                LIMIT %s
                """,
                (tid, min(editions_per_title, limit - len(pubs))),
            )
            pubs.extend(cur.fetchall())
        return book_results(cur, pubs)


@app.get("/series/search")
def search_series(q: str, limit: int = 20):
    if len(q.strip()) < 2:
        raise HTTPException(status_code=400, detail="query too short")
    like = f"%{q.strip()}%"
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT series_id, series_title FROM series WHERE series_title LIKE %s LIMIT %s",
            (like, limit),
        )
        rows = cur.fetchall()
        out = []
        for row in rows:
            cur.execute(
                "SELECT count(*) AS n FROM titles WHERE series_id = %s AND title_ttype IN %s",
                (row["series_id"], BOOK_TTYPES),
            )
            count_row = cur.fetchone()
            out.append({
                "provider": "isfdb",
                "provider_display": "ISFDB",
                "name": row["series_title"],
                "description": "",
                "total_count": count_row["n"] if count_row else None,
                "is_complete": False,
                "cover_url": "",
                "external_id": str(row["series_id"]),
                "external_source": "isfdb",
                "status": "",
                "original_language": "",
                "publication_year": None,
                "demographic": "",
                "genres": [],
                "url": f"https://www.isfdb.org/cgi-bin/pl.cgi?{row['series_id']}",
            })
        return out


class SeriesIds(BaseModel):
    ids: list[int]


@app.post("/series/parents")
def series_parents(query: SeriesIds):
    """The given series and every series they sit inside, up to the top:
    ISFDB files a title in one series only, but a series can be part of a
    bigger one (Cordelia Vorkosigan, in Vorkosigan Universe).
    `parent_position` is its number there (Heritage of Shannara is 2 in
    Shannara Universe), null when ISFDB doesn't say, as for 41% of them."""
    if not query.ids:
        raise HTTPException(status_code=400, detail="ids needed")
    found: dict[int, dict] = {}
    wanted = set(query.ids)
    asked: set[int] = set()
    with db() as conn, conn.cursor() as cur:
        while wanted:  # one step up at a time; each id asked once, so a loop or a missing parent ends
            asked |= wanted
            cur.execute(
                "SELECT series_id, series_title, series_parent, series_parent_position FROM series WHERE series_id IN %s",
                (sorted(wanted),),
            )
            for r in cur.fetchall():
                found[r["series_id"]] = {
                    "id": r["series_id"],
                    "name": series_name(r["series_title"]),
                    "parent_id": r["series_parent"] or None,
                    "parent_position": r["series_parent_position"],
                }
            wanted = {s["parent_id"] for s in found.values() if s["parent_id"]} - asked
    return {"series": sorted(found.values(), key=lambda s: s["id"])}


def nested_series(cur, series_id: int) -> list[int]:
    """A series and every series inside it, however deep."""
    ids, level = [series_id], [series_id]
    while level:
        cur.execute("SELECT series_id FROM series WHERE series_parent IN %s", (level,))
        level = sorted({r["series_id"] for r in cur.fetchall()} - set(ids))
        ids += level
    return ids


def filed_elsewhere(cur, series_ids: list[int]) -> list[dict]:
    """The English books that belong in these series though ISFDB files
    another record there: a translation's original (The Three-Body Problem),
    a novella's text (All Systems Red). See TITLE_SERIES, add_novella_series."""
    cur.execute(
        """
        SELECT t.title_id, t.title_title, main.title_seriesnum, t.title_copyright, t.title_ttype, t.title_parent, main.series_id, l.lang_code
        FROM titles main
        JOIN languages ml ON ml.lang_id = main.title_language AND ml.lang_code <> 'eng'
        JOIN titles t ON t.title_parent = main.title_id
        JOIN languages l ON l.lang_id = t.title_language AND l.lang_code = 'eng'
        WHERE main.series_id IN %s AND t.title_ttype IN %s AND (t.series_id IS NULL OR t.series_id = 0)
        """,
        (series_ids, BOOK_TTYPES),
    )
    rows = list(cur.fetchall())
    cur.execute(
        """
        SELECT DISTINCT cb.title_id, cb.title_title, story.title_seriesnum, cb.title_copyright, cb.title_ttype, cb.title_parent,
               story.series_id, l.lang_code
        FROM titles story
        JOIN pub_content pc ON pc.title_id = story.title_id
        JOIN pub_content held ON held.pub_id = pc.pub_id
        JOIN titles cb ON cb.title_id = held.title_id AND cb.title_ttype = 'CHAPBOOK' AND cb.title_title = story.title_title
        JOIN languages l ON l.lang_id = cb.title_language AND l.lang_code = 'eng'
        WHERE story.series_id IN %s AND story.title_ttype = 'SHORTFICTION' AND (cb.series_id IS NULL OR cb.series_id = 0)
        """,
        (series_ids,),
    )
    return list({r["title_id"]: r for r in rows + list(cur.fetchall())}.values())


@app.get("/series/{series_id}/volumes")
def series_volumes(series_id: int, nested: bool = False):
    """A series' book-length titles in its order; with `nested`, those of
    every series inside it too, each naming its own (`series_id`), and the
    English books filed there through another record (filed_elsewhere)."""
    with db() as conn, conn.cursor() as cur:
        series_ids = nested_series(cur, series_id) if nested else [series_id]
        cur.execute(
            """
            SELECT t.title_id, t.title_title, t.title_seriesnum, t.title_copyright, t.title_ttype, t.title_parent, t.series_id, l.lang_code
            FROM titles t
            LEFT JOIN languages l ON l.lang_id = t.title_language
            WHERE t.series_id IN %s AND t.title_ttype IN %s
            ORDER BY t.title_seriesnum IS NULL, t.title_seriesnum ASC, t.title_copyright ASC
            """,
            (series_ids, BOOK_TTYPES),
        )
        titles = list(cur.fetchall())
        if nested:
            titles += filed_elsewhere(cur, series_ids)
            titles.sort(key=lambda t: (t["title_seriesnum"] is None, t["title_seriesnum"] or 0, str(t["title_copyright"] or "")))
        if not titles:
            raise HTTPException(status_code=404, detail="series not found or has no book-length volumes")

        # In one go: a universe can hold hundreds of titles.
        ids = [t["title_id"] for t in titles]
        cur.execute(
            """
            SELECT pc.title_id, p.pub_frontimage FROM pub_content pc
            JOIN pubs p ON p.pub_id = pc.pub_id
            WHERE pc.title_id IN %s AND p.pub_frontimage IS NOT NULL AND p.pub_frontimage <> ''
            ORDER BY p.pub_year ASC
            """,
            (ids,),
        )
        covers: dict[int, str] = {}
        for r in cur.fetchall():
            covers.setdefault(r["title_id"], r["pub_frontimage"])
        cur.execute(
            """
            SELECT ca.title_id, a.author_canonical FROM canonical_author ca
            JOIN authors a ON a.author_id = ca.author_id
            WHERE ca.title_id IN %s
            """,
            (ids,),
        )
        authors: dict[int, list[str]] = {}
        for r in cur.fetchall():
            authors.setdefault(r["title_id"], []).append(r["author_canonical"])
        return [{
            "position": float(t["title_seriesnum"]) if t["title_seriesnum"] is not None else 0.0,
            "title": t["title_title"],
            "release_date": date_str(t.get("title_copyright")),
            "cover_url": covers.get(t["title_id"], ""),
            "external_id": str(t["title_id"]),
            # Added 2026-11-08 for opsimath's series pages: a series can
            # hold a translation's own omnibus (Le cycle de Tiamat).
            "language": t.get("lang_code") or "",
            "authors": authors.get(t["title_id"], []),
            # NOVEL, OMNIBUS, …; and the series it's filed in itself.
            "type": t["title_ttype"],
            "series_id": t["series_id"],
            # The title this is a variant or translation of: two translations
            # of one book name the same.
            "main_title_id": t["title_parent"] or None,
        } for t in titles]


@app.get("/titles/{title_id}")
def fetch_title(title_id: int):
    """A title's main title and every variant of it — the main (parent)
    title is ISFDB's canonical one, generally the title of first
    publication; variants are later retitlings, other credits and
    translations. Lets a consumer tell a book known by another title (Extro
    is a variant of The Computer Connection) from one linked to the wrong
    record."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT title_id, title_title, title_parent, title_ttype FROM titles WHERE title_id = %s", (title_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="title not found")
        main_id = row["title_parent"] or row["title_id"]
        cur.execute(
            """
            SELECT t.title_id, t.title_title, t.title_ttype, t.title_copyright, t.title_storylen, l.lang_code
            FROM titles t LEFT JOIN languages l ON l.lang_id = t.title_language
            WHERE t.title_id = %s OR t.title_parent = %s
            """,
            (main_id, main_id),
        )
        rows = cur.fetchall()
        main = next((r for r in rows if r["title_id"] == main_id), None)
        # Who wrote it (added 2026-11-13: opsimath checks a book's authors
        # against them): the main title's credited authors (ca_status 1 —
        # not a review's or interview's subject), and the names its variants
        # are credited under that aren't one of those — pseudonyms, house
        # names, misprints — each with the main authors it's a pseudonym of.
        def credits(title_ids):
            if not title_ids:
                return []
            cur.execute(
                f"""
                SELECT DISTINCT a.author_id, a.author_canonical FROM canonical_author ca
                JOIN authors a ON a.author_id = ca.author_id
                WHERE ca.ca_status = 1 AND ca.title_id IN ({", ".join(["%s"] * len(title_ids))})
                """,
                tuple(title_ids),
            )
            return cur.fetchall()

        authors = credits([main_id])
        author_ids = {a["author_id"] for a in authors}
        aliases = []
        for a in credits([r["title_id"] for r in rows if r["title_id"] != main_id]):
            if a["author_id"] in author_ids:
                continue
            cur.execute("SELECT author_id FROM pseudonyms WHERE pseudonym = %s", (a["author_id"],))
            of = [r["author_id"] for r in cur.fetchall() if r["author_id"] in author_ids]
            aliases.append({"id": str(a["author_id"]), "name": a["author_canonical"], "of": [str(i) for i in of]})
        # Its awards — won or shortlisted, under any of its titles (added
        # 2026-11-13: opsimath's book-page badges).
        awards = title_awards(cur, [r["title_id"] for r in rows])
        return {
            "id": title_id,
            "title": row["title_title"],
            "type": row["title_ttype"],
            # The main title's type, first-publication year and language
            # (added 2026-11-13: opsimath syncs a book's form, year and
            # original language from them).
            "main": {"id": main_id, "title": (main or {}).get("title_title") or row["title_title"],
                     "language": (main or {}).get("lang_code") or "",
                     "type": (main or {}).get("title_ttype") or row["title_ttype"],
                     "year": date_year((main or {}).get("title_copyright")),
                     "length": (main or {}).get("title_storylen") or "",
                     "authors": [{"id": str(a["author_id"]), "name": a["author_canonical"]} for a in authors],
                     "author_aliases": aliases,
                     "awards": awards},
            "variants": [{"id": r["title_id"], "title": r["title_title"], "language": r.get("lang_code") or ""}
                         for r in rows if r["title_id"] != main_id],
        }


def title_awards(cur, ids):
    """Awards won or shortlisted under any of `ids` — [] before the mirror
    has the award tables (a refresh after 2026-11-13 loads them)."""
    try:
        cur.execute(
            f"""
            SELECT a.award_year, a.award_level, c.award_cat_id, c.award_cat_name, t.award_type_id, t.award_type_name
            FROM title_awards ta
            JOIN awards a ON a.award_id = ta.award_id
            JOIN award_cats c ON c.award_cat_id = a.award_cat_id
            JOIN award_types t ON t.award_type_id = a.award_type_id
            WHERE ta.title_id IN ({", ".join(["%s"] * len(ids))})
            ORDER BY a.award_year
            """,
            tuple(ids),
        )
    except pymysql.err.ProgrammingError:
        return []
    return [{"award": r["award_type_name"], "award_id": str(r["award_type_id"]), "category": r["award_cat_name"],
             "category_id": str(r["award_cat_id"]), "year": date_year(r.get("award_year")),
             "status": award_level_status(r.get("award_level"))}
            for r in cur.fetchall() if award_level_status(r.get("award_level"))]


# --- Awards (added 2026-11-13 for opsimath's reading lists) -------------
# ISFDB's award_level: 1 is the winner; 2-70 the other nominees, in
# finishing order where known; 71 and up are notes ("No award", "withdrawn",
# "not on ballot") rather than shortlist places.
SHORTLIST_MAX_LEVEL = 70


def award_level_status(level) -> str | None:
    try:
        n = int(level)
    except (TypeError, ValueError):
        return None
    if n == 1:
        return "winner"
    if 2 <= n <= SHORTLIST_MAX_LEVEL:
        return "shortlisted"
    return None


@app.get("/awards")
def award_types():
    """Every award ISFDB records, with its categories: [{id, code, name,
    short_name, poll, non_genre, categories: [{id, name, entries}]}]."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM award_types ORDER BY award_type_name")
        types = cur.fetchall()
        cur.execute(
            """
            SELECT c.award_cat_id, c.award_cat_name, c.award_cat_type_id, c.award_cat_order, COUNT(a.award_id) AS entries
            FROM award_cats c LEFT JOIN awards a ON a.award_cat_id = c.award_cat_id
            GROUP BY c.award_cat_id, c.award_cat_name, c.award_cat_type_id, c.award_cat_order
            """
        )
        cats = {}
        for c in cur.fetchall():
            cats.setdefault(c["award_cat_type_id"], []).append(c)
        return [{
            "id": str(t["award_type_id"]),
            "code": t.get("award_type_code") or "",
            "name": t["award_type_name"],
            "short_name": t.get("award_type_short_name") or "",
            "poll": (t.get("award_type_poll") or "") == "Yes",
            "non_genre": (t.get("award_type_non_genre") or "") == "Yes",
            "categories": [{"id": str(c["award_cat_id"]), "name": c["award_cat_name"], "entries": c["entries"]}
                           for c in sorted(cats.get(t["award_type_id"], []), key=lambda c: (c["award_cat_order"] or 999, c["award_cat_name"]))],
        } for t in types]


@app.get("/awards/categories/{cat_id}")
def award_category(cat_id: int):
    """One award category's entries, every year: {id, name, award: {id,
    name}, entries: [{year, level, status (winner | shortlisted | null),
    title, author, title_id, main_title_id, type}]} — title_id null when
    ISFDB doesn't link the entry to a title (a film, a person)."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.award_cat_id, c.award_cat_name, t.award_type_id, t.award_type_name
            FROM award_cats c JOIN award_types t ON t.award_type_id = c.award_cat_type_id
            WHERE c.award_cat_id = %s
            """,
            (cat_id,),
        )
        cat = cur.fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="award category not found")
        cur.execute(
            """
            SELECT a.award_id, a.award_title, a.award_author, a.award_year, a.award_level,
                   ta.title_id, t.title_parent, t.title_ttype
            FROM awards a
            LEFT JOIN title_awards ta ON ta.award_id = a.award_id
            LEFT JOIN titles t ON t.title_id = ta.title_id
            WHERE a.award_cat_id = %s
            ORDER BY a.award_year, CAST(a.award_level AS UNSIGNED), a.award_id
            """,
            (cat_id,),
        )
        entries = [{
            "year": date_year(r.get("award_year")),
            "level": str(r.get("award_level") or ""),
            "status": award_level_status(r.get("award_level")),
            "title": r.get("award_title") or "",
            "author": r.get("award_author") or "",
            "title_id": r.get("title_id"),
            "main_title_id": (r.get("title_parent") or r.get("title_id")) or None,
            "type": r.get("title_ttype") or "",
        } for r in cur.fetchall()]
        return {"id": str(cat["award_cat_id"]), "name": cat["award_cat_name"],
                "award": {"id": str(cat["award_type_id"]), "name": cat["award_type_name"]}, "entries": entries}


@app.get("/pubseries/{pub_series_id}")
def publication_series(pub_series_id: int):
    """A publisher's line (ISFDB publication series) and every printing in
    it, in line order — numbered ones by number, then the rest by date."""
    with db() as conn, conn.cursor() as cur:
        try:
            cur.execute("SELECT pub_series_id, pub_series_name FROM pub_series WHERE pub_series_id = %s", (pub_series_id,))
        except pymysql.err.ProgrammingError as e:
            if e.args and e.args[0] == NO_TABLE:
                raise HTTPException(status_code=503, detail="publication series not imported yet — awaiting the next mirror refresh")
            raise
        series = cur.fetchone()
        if not series:
            raise HTTPException(status_code=404, detail="publication series not found")
        cur.execute(
            """
            SELECT * FROM pubs WHERE pub_series_id = %s
            ORDER BY (pub_series_num IS NULL OR pub_series_num = '') ASC,
                     CAST(pub_series_num AS UNSIGNED) ASC, pub_series_num ASC, pub_year ASC
            """,
            (pub_series_id,),
        )
        return {
            "id": series["pub_series_id"],
            "name": series["pub_series_name"],
            "publications": book_results(cur, cur.fetchall()),
        }


class ReleasesQuery(BaseModel):
    author_ids: list[int]
    since: str  # YYYY-MM-DD


@app.post("/releases")
def releases(query: ReleasesQuery):
    """Book-length title records first published on or after `since`
    (forthcoming ones included), by any of `author_ids` or their pen names
    either way round — new books by the authors a catalogue already has
    (opsimath's nightly "new books by your authors", 2026-12-06; it
    replaced scraping ISFDB's forthcoming-books page). Each with its type,
    language, the title it's a variant of (a retitling or translation), and
    its authors with their death dates, for the caller to judge what counts
    as new. `matched_author_ids`: which of the given ids led to it.
    `variant_of_language` / `variant_of_date`: the original a variant is of
    (a new English translation vs an old book retitled);
    `contents_first_date`: the earliest of the stories inside it (a
    chapbook of a 1950s story is a reprint, whatever its own date)."""
    ids = sorted(set(query.author_ids))
    if not ids or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", query.since):
        raise HTTPException(status_code=400, detail="author_ids and since (YYYY-MM-DD) needed")
    with db() as conn, conn.cursor() as cur:
        # each given author's pen names and real names, mapped back to it
        cur.execute(
            "SELECT author_id AS a, pseudonym AS b FROM pseudonyms WHERE author_id IN %s OR pseudonym IN %s",
            (ids, ids),
        )
        given = set(ids)
        via: dict[int, set[int]] = {i: {i} for i in ids}
        for r in cur.fetchall():
            for mine, other in ((r["a"], r["b"]), (r["b"], r["a"])):
                if mine in given:
                    via.setdefault(other, set()).add(mine)
        cur.execute(
            """
            SELECT t.title_id, t.title_title, t.title_copyright, t.title_ttype, t.title_parent,
                   l.lang_code, ca.author_id
            FROM canonical_author ca
            JOIN titles t ON t.title_id = ca.title_id
            LEFT JOIN languages l ON l.lang_id = t.title_language
            WHERE ca.author_id IN %s AND t.title_ttype IN %s
              AND t.title_copyright >= %s AND t.title_copyright <> '8888-00-00'
            """,
            (list(via), BOOK_TTYPES, query.since),
        )
        titles: dict[int, dict] = {}
        for r in cur.fetchall():
            t = titles.setdefault(r["title_id"], {
                "_isfdb_title_id": r["title_id"],
                "title": r["title_title"],
                "type": r["title_ttype"],
                "date": date_str(r["title_copyright"]) or None,
                "language": r.get("lang_code") or "",
                "variant_of": r.get("title_parent") or None,
                "matched_author_ids": set(),
            })
            t["matched_author_ids"] |= via.get(r["author_id"], set())
        if not titles:
            return []
        cur.execute(
            """
            SELECT ca.title_id, a.author_id, a.author_canonical, a.author_deathdate
            FROM canonical_author ca JOIN authors a ON a.author_id = ca.author_id
            WHERE ca.title_id IN %s
            """,
            (list(titles),),
        )
        authors: dict[int, list] = {}
        for r in cur.fetchall():
            authors.setdefault(r["title_id"], []).append({
                "id": r["author_id"], "name": r["author_canonical"],
                "died_date": date_str(r.get("author_deathdate")) or None,
            })
        parents = [t["variant_of"] for t in titles.values() if t["variant_of"]]
        originals: dict[int, dict] = {}
        if parents:
            cur.execute(
                "SELECT t.title_id, t.title_copyright, l.lang_code FROM titles t"
                " LEFT JOIN languages l ON l.lang_id = t.title_language WHERE t.title_id IN %s",
                (parents,),
            )
            originals = {r["title_id"]: r for r in cur.fetchall()}
        cur.execute(
            """
            SELECT pc.title_id, MIN(NULLIF(t2.title_copyright, '0000-00-00')) AS first
            FROM pub_content pc
            JOIN pub_content pc2 ON pc2.pub_id = pc.pub_id
            JOIN titles t2 ON t2.title_id = pc2.title_id
            WHERE pc.title_id IN %s AND t2.title_ttype IN ('SHORTFICTION', 'NOVEL')
            GROUP BY pc.title_id
            """,
            (list(titles),),
        )
        contents = {r["title_id"]: r["first"] for r in cur.fetchall()}
        out = []
        for tid, t in titles.items():
            original = originals.get(t["variant_of"]) or {}
            out.append({
                **t, "matched_author_ids": sorted(t["matched_author_ids"]), "authors": authors.get(tid, []),
                "variant_of_language": original.get("lang_code") or None,
                "variant_of_date": date_str(original.get("title_copyright")) or None,
                "contents_first_date": date_str(contents.get(tid)) or None,
            })
        return sorted(out, key=lambda t: (t["date"] or "", t["_isfdb_title_id"]))


def editor_titles(cur, series_ids) -> dict:
    """{series_id: [title_id]} of the EDITOR records in each magazine.
    A year credited to a variant of the editor's name is a variant title,
    which names no series itself, only its main title does: 82 issues of
    Astounding / Analog (15031) and 11 of Interzone (2026-12-28)."""
    found: dict = {sid: [] for sid in series_ids}
    if not found:
        return found
    ids = list(found)
    cur.execute(
        "SELECT title_id, series_id FROM titles WHERE title_ttype = 'EDITOR' AND series_id IN %s",
        (ids,),
    )
    for r in cur.fetchall():
        found[r["series_id"]].append(r["title_id"])
    cur.execute(
        """
        SELECT t.title_id, main.series_id FROM titles main
        JOIN titles t ON t.title_parent = main.title_id
            AND (main.title_language = t.title_language OR main.title_language IS NULL OR t.title_language IS NULL)
        WHERE main.title_ttype = 'EDITOR' AND main.series_id IN %s
            AND t.title_ttype = 'EDITOR' AND (t.series_id IS NULL OR t.series_id <= 0)
        """,
        (ids,),
    )
    for r in cur.fetchall():
        found[r["series_id"]].append(r["title_id"])
    return found


@app.get("/magazines/search")
def search_magazines(q: str, limit: int = 20):
    """Magazines by name, exact names first, then the longest runs. One
    magazine can be several of ISFDB's series (Astounding Stories, Astounding /
    Analog, Analog), which share a `parent`."""
    q = q.strip()
    if len(q) < 2:
        raise HTTPException(status_code=400, detail="query too short")
    like = "%" + re.sub(r"([%_\\])", r"\\\1", q) + "%"
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.series_id, s.series_title, p.series_id AS parent_id, p.series_title AS parent_title
            FROM series s LEFT JOIN series p ON p.series_id = s.series_parent
            WHERE s.series_title LIKE %s
            """,
            (like,),
        )
        series = {r["series_id"]: r for r in cur.fetchall()}
        magazine_of = {tid: sid for sid, tids in editor_titles(cur, series).items() for tid in tids}
        pubs: dict = {}
        if magazine_of:
            cur.execute(
                """
                SELECT pc.title_id, p.pub_id, p.pub_year FROM pub_content pc
                JOIN pubs p ON p.pub_id = pc.pub_id
                WHERE pc.title_id IN %s AND p.pub_ctype IN %s
                """,
                (list(magazine_of), MAGAZINE_CTYPES),
            )
            for r in cur.fetchall():
                pubs.setdefault(magazine_of[r["title_id"]], {})[r["pub_id"]] = date_year(r["pub_year"])
        out = []
        for sid, found in pubs.items():
            years = [y for y in found.values() if y]
            s = series[sid]
            out.append({
                "id": sid,
                "name": s["series_title"],
                "parent": {"id": s["parent_id"], "name": s["parent_title"]} if s["parent_id"] else None,
                "publication_count": len(found),
                "first_year": min(years, default=None),
                "last_year": max(years, default=None),
            })
        out.sort(key=lambda m: (m["name"].lower() != q.lower(), -m["publication_count"], m["id"]))
        return out[:limit]


@app.get("/magazines/{series_id}/issues")
def magazine_issues(series_id: int):
    """Every publication of a magazine, in date order. A publication is one
    printing of an issue, so an issue sold in print and as an ebook is here
    twice. ISFDB has no field for an issue's number: it's free text in the
    note ("#94 ..."), handed over as it is for the consumer to read."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT series_id, series_title FROM series WHERE series_id = %s", (series_id,))
        series = cur.fetchone()
        titles = editor_titles(cur, [series_id])[series_id]
        if not series or not titles:
            raise HTTPException(status_code=404, detail="magazine not found")
        cur.execute(
            """
            SELECT DISTINCT p.pub_id, p.pub_title, p.pub_year, p.pub_ptype, p.pub_ctype, p.pub_price,
                   p.pub_pages, p.pub_isbn, p.pub_catalog, p.pub_frontimage, pb.publisher_name, n.note_note
            FROM pub_content pc
            JOIN pubs p ON p.pub_id = pc.pub_id
            LEFT JOIN publishers pb ON pb.publisher_id = p.publisher_id
            LEFT JOIN notes n ON n.note_id = p.note_id
            WHERE pc.title_id IN %s AND p.pub_ctype IN %s
            """,
            (titles, MAGAZINE_CTYPES),
        )
        pubs = cur.fetchall()
        artists: dict = {}
        if pubs:
            cur.execute(
                """
                SELECT DISTINCT pc.pub_id, a.author_canonical
                FROM pub_content pc
                JOIN titles t ON t.title_id = pc.title_id
                JOIN canonical_author ca ON ca.title_id = t.title_id
                JOIN authors a ON a.author_id = ca.author_id
                WHERE pc.pub_id IN %s AND t.title_ttype = 'COVERART'
                """,
                ([p["pub_id"] for p in pubs],),
            )
            for r in cur.fetchall():
                artists.setdefault(r["pub_id"], []).append(r["author_canonical"])
        out = [{
            "id": p["pub_id"],
            "title": p["pub_title"] or "",
            "date": date_str(p["pub_year"]),
            "type": p["pub_ctype"],
            "binding": p["pub_ptype"] or "",
            "publisher": p["publisher_name"] or "",
            "price": p["pub_price"] or "",
            "page_count": parse_page_count(p["pub_pages"]),
            "isbn": clean_isbn(p["pub_isbn"] or ""),
            "catalog_id": p["pub_catalog"] or "",
            "cover_url": p["pub_frontimage"] or "",
            "cover_artists": artists.get(p["pub_id"], []),
            "note": p["note_note"] or "",
        } for p in pubs]
        # undated last
        out.sort(key=lambda p: (p["date"] == "", p["date"], p["id"]))
        return {"id": series["series_id"], "name": series["series_title"], "publications": out}


@app.get("/authors/search")
def search_authors(q: str, limit: int = 20):
    if len(q.strip()) < 2:
        raise HTTPException(status_code=400, detail="query too short")
    like = f"%{q.strip()}%"
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT author_id, author_canonical FROM authors WHERE author_canonical LIKE %s LIMIT %s",
            (like, limit),
        )
        return [
            {
                "external_id": str(r["author_id"]),
                "name": r["author_canonical"],
                "bio": "",
                "photo_url": "",
            }
            for r in cur.fetchall()
        ]


@app.get("/authors/{author_id}")
def fetch_author(author_id: int, works: bool = True):
    # works=false skips the bibliography — one query per title, so ~27s
    # for a prolific author (Asimov, 768 works) — for callers that only
    # need the profile itself (e.g. opsimath's living/dead check).
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM authors WHERE author_id = %s", (author_id,))
        author = cur.fetchone()
        if not author:
            raise HTTPException(status_code=404, detail="author not found")

        bio = ""
        if author.get("note_id"):
            cur.execute("SELECT note_note FROM notes WHERE note_id = %s", (author["note_id"],))
            note = cur.fetchone()
            bio = (note or {}).get("note_note") or ""

        cur.execute(
            "SELECT a.author_id, a.author_canonical FROM pseudonyms p JOIN authors a ON a.author_id = p.pseudonym"
            " WHERE p.author_id = %s ORDER BY a.author_canonical",
            (author_id,),
        )
        pseudonyms = cur.fetchall()
        pseudonym_ids = [r["author_id"] for r in pseudonyms]
        # The other way (added 2026-11-13 for opsimath's author pages): whose
        # name this is — Claire North is a pseudonym of Catherine Webb.
        cur.execute(
            "SELECT a.author_id, a.author_canonical FROM pseudonyms p JOIN authors a ON a.author_id = p.author_id"
            " WHERE p.pseudonym = %s ORDER BY a.author_canonical",
            (author_id,),
        )
        pseudonym_of = cur.fetchall()

        titles = []
        if works:
            cur.execute(
                """
                SELECT DISTINCT t.title_id, t.title_title, t.title_copyright, t.title_ttype, t.title_parent,
                       t.series_id, t.title_seriesnum, s.series_title, l.lang_code
                FROM canonical_author ca
                JOIN titles t ON t.title_id = ca.title_id
                LEFT JOIN series s ON s.series_id = t.series_id
                LEFT JOIN languages l ON l.lang_id = t.title_language
                WHERE ca.author_id = %s AND t.title_ttype IN %s
                ORDER BY t.title_copyright ASC
                """,
                (author_id, BOOK_TTYPES),
            )
            titles = cur.fetchall()
        works_out = []
        for t in titles:
            cur.execute(
                """
                SELECT p.pub_isbn, p.pub_frontimage FROM pub_content pc
                JOIN pubs p ON p.pub_id = pc.pub_id
                WHERE pc.title_id = %s
                ORDER BY p.pub_year ASC
                LIMIT 1
                """,
                (t["title_id"],),
            )
            pub = cur.fetchone() or {}
            isbn = clean_isbn(pub.get("pub_isbn") or "")
            isbn10 = isbn if len(isbn) == 10 else (isbn13_to_10(isbn) if len(isbn) == 13 else None)
            isbn13 = isbn if len(isbn) == 13 else (isbn10_to_13(isbn) if len(isbn) == 10 else None)
            works_out.append({
                "title": t["title_title"],
                "isbn_13": isbn13 or "",
                "isbn_10": isbn10 or "",
                "publish_year": date_year(t.get("title_copyright")),
                "cover_url": pub.get("pub_frontimage") or "",
                # Added 2026-11-08 for opsimath's author pages: which title,
                # what kind (NOVEL, OMNIBUS…), its language, the title it's
                # a variant of (a retitling or translation; null if none),
                # and its series.
                "_isfdb_title_id": t["title_id"],
                "type": t.get("title_ttype") or "",
                "language": t.get("lang_code") or "",
                "variant_of": t.get("title_parent") or None,
                "_isfdb_series_id": t.get("series_id"),
                "_isfdb_series_num": t.get("title_seriesnum"),
                "series": t.get("series_title") or "",
            })

        return {
            "provider": "isfdb",
            "external_id": str(author_id),
            "name": author["author_canonical"],
            "legal_name": author.get("author_legalname") or "",
            "bio": bio,
            "born_date": date_str(author.get("author_birthdate")) or None,
            "died_date": date_str(author.get("author_deathdate")) or None,
            "nationality": "",
            "photo_url": author.get("author_image") or "",
            "pseudonym_ids": [str(p) for p in pseudonym_ids],
            "pseudonyms": [{"id": str(r["author_id"]), "name": r["author_canonical"]} for r in pseudonyms],
            "pseudonym_of": [{"id": str(r["author_id"]), "name": r["author_canonical"]} for r in pseudonym_of],
            "works": works_out,
        }


@app.exception_handler(pymysql.MySQLError)
def db_error_handler(request, exc):
    return JSONResponse(status_code=503, content={"error": f"database error: {exc}"})
