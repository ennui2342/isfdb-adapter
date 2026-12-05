# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Mark Cheverton

"""Weekly ISFDB mirror refresh.

1. List ISFDB's shared "Backups" Google Drive folder (public, no login) for
   the newest 5.5-compatible MySQL dump. This used to go via the ISFDB wiki
   downloads page instead, scraping the same Drive link out of a "Database
   Backups" table there — that broke when Cloudflare's protection on the
   wiki started blocking `cloudscraper` too; ISFDB shared this folder
   directly as the replacement, so it's now the primary source. If that
   folder goes quiet, ISFDB's backups blog page says where it moved to.
2. Download it via gdown (handles Google Drive's large-file confirm-token
   flow) to a local scratch file.
3. Import into a staging database, sanity-check row counts, then atomically
   swap it in for the live `isfdb` database via a single multi-table RENAME.
4. Delete the scratch file and the previous week's now-orphaned tables.

A failed run leaves last week's data live — the swap only happens after the
staging import is verified.
"""
import datetime
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile

import gdown
import pymysql
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("isfdb-refresh")

DB_HOST = os.environ.get("DB_HOST", "isfdb-db")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "root")
DB_PASSWORD = os.environ["MARIADB_ROOT_PASSWORD"]

# Optional — same "visibility layer, never load-bearing" stance as
# opsimath's own Notifications::DiscordNotifier. Mark, 2026-08-19: this
# run has zero visibility anywhere (plain stdout logging only) and he
# suspects it causes a brief load/latency blip while importing/rebuilding
# indexes — wants to correlate against that, which needs to know *when* a
# run starts and how long it actually took, not just success/failure
# after the fact. Posts to an incoming webhook (the homelab channel, with
# the cluster's other ops messages), not a bot: it only ever posts, and a
# webhook URL can do nothing but post to its one channel (2026-11-25).
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK")
DISCORD_COLOR_BY_LEVEL = {"info": 0x5865F2, "warn": 0xFAA61A, "error": 0xED4245}

# ISFDB's shared "Backups" folder — public, "Anyone with the link" viewer,
# no auth needed. Moved 2026-12-05 (the old folder,
# 1Rwb0APUw2HwHo5uLqCRe52hDlyVkKeHv, stopped at the 2026-11-14 dump);
# confirmed against
# https://drive.google.com/drive/folders/1AYZeKh4Jmv1FRQjrFYDPCv78aQfICohP
BACKUPS_FOLDER_ID = "1AYZeKh4Jmv1FRQjrFYDPCv78aQfICohP"

# ISFDB keeps the current Backups folder's link on this blog page, for when
# the folder moves (added 2026-12-05, after the move above). Read only when
# BACKUPS_FOLDER_ID has gone quiet: see find_latest_backup.
BACKUPS_PAGE_URL = "https://isfdb.blogspot.com/p/backups.html"
_FOLDER_LINK_RE = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]{10,})")

# ISFDB posts a new backup roughly weekly; if the newest one we can see is
# older than this, either they've missed a week or find_latest_backup's
# folder scrape (see its docstring) silently returned a stale view — either
# way, better to fail loudly than mirror an old snapshot.
MAX_BACKUP_AGE_DAYS = 14

# Sanity thresholds — ISFDB is a large, long-running database; a dump with
# fewer rows than this is almost certainly a truncated/failed download.
MIN_TITLES = 500_000
MIN_PUBS = 200_000

# Tables adapter.py actually queries. Everything else in ISFDB's dump is the
# site's own MediaWiki editing/moderation machinery — user accounts, edit
# history, view-count analytics, verification workflow queues — roughly half
# the dump's total row count (~12.9M of ~26M rows) that we never touch.
# Skipping it at import time (not just dropping it after) is what actually
# saves time, since writing the rows is the expensive part.
WANTED_TABLES = frozenset({
    "authors", "canonical_author", "languages", "notes", "pseudonyms",
    "pub_authors", "pub_content", "pub_series", "publishers", "pubs", "series", "titles",
    "awards", "award_types", "award_cats", "title_awards",
})  # pub_series: publication series names (publishers' lines) — 2026-11-08;
# awards, award_types, award_cats, title_awards: award winners and
# shortlists (opsimath's reading lists) — 2026-11-13


def notify_discord(title: str, fields: dict, level: str = "info") -> None:
    """POST an embed to the DISCORD_WEBHOOK incoming webhook. Does nothing
    if not configured. A notification failure must never fail the refresh
    itself — logged and swallowed, same as opsimath's own
    Notifications.notify does on its side.
    """
    if not DISCORD_WEBHOOK:
        return
    try:
        resp = requests.post(
            DISCORD_WEBHOOK,
            json={"username": "isfdb-refresh", "embeds": [{
                "title": title,
                "color": DISCORD_COLOR_BY_LEVEL.get(level, DISCORD_COLOR_BY_LEVEL["info"]),
                "fields": [{"name": k, "value": str(v) or "—", "inline": True} for k, v in fields.items()],
            }]},
            timeout=10,
        )
        if not resp.ok:
            # Not raise_for_status(): its message carries the URL, and the
            # webhook URL is the credential — keep it out of the logs.
            log.warning("discord notification failed: HTTP %s", resp.status_code)
    except Exception as e:
        log.warning("discord notification failed: %s", type(e).__name__)


# Matches this folder's naming convention, e.g. backup-MySQL-55-2026-08-22.zip
_BACKUP_NAME_RE = re.compile(r"^backup-MySQL-55-(\d{4}-\d{2}-\d{2})\.zip$")


def newest_backup_in(folder_id: str) -> tuple[str, str]:
    """Returns (file_id, date) for the newest 5.5-compatible MySQL dump in
    one of ISFDB's shared Backups Drive folders.

    gdown's folder listing scrapes a preview payload Google embeds in the
    folder page's HTML rather than paginating the true full listing — for a
    folder this size (hundreds of files going back to 2019) it only returns
    a few dozen entries. But that snippet has reliably spanned both ends of
    the name-sorted list in testing, which is enough since we only need the
    newest file (names sort chronologically, being zero-padded ISO dates)
    — and MAX_BACKUP_AGE_DAYS catches it if that ever stops holding.
    """
    entries = gdown.download_folder(
        id=folder_id, skip_download=True, quiet=True, remaining_ok=True,
    )
    if not entries:
        raise RuntimeError(
            f"could not list ISFDB backups Drive folder {folder_id} — folder id or sharing may have changed"
        )

    best_date = None
    best_id = None
    for entry in entries:
        m = _BACKUP_NAME_RE.match(entry.path)
        if not m:
            continue
        date_text = m.group(1)
        if best_date is None or date_text > best_date:
            best_date = date_text
            best_id = entry.id

    if best_id is None:
        raise RuntimeError(
            f"no backup-MySQL-55-*.zip files found in Drive folder {folder_id} — naming convention may have changed"
        )
    return best_id, best_date


def backup_age_days(date_text: str) -> int:
    return (datetime.date.today() - datetime.date.fromisoformat(date_text)).days


def folder_from_backups_page() -> str:
    """The Drive folder ISFDB's backups blog page currently links to."""
    resp = requests.get(BACKUPS_PAGE_URL, timeout=30)
    resp.raise_for_status()
    m = _FOLDER_LINK_RE.search(resp.text)
    if not m:
        raise RuntimeError(f"no Drive folder link on {BACKUPS_PAGE_URL} — its layout may have changed")
    return m.group(1)


def find_latest_backup() -> tuple[str, str]:
    """Returns (file_id, date) for the newest dump, from BACKUPS_FOLDER_ID,
    or from the folder ISFDB's backups page links to if that one has gone
    quiet.

    A quiet folder means either ISFDB hasn't posted for a while (normal:
    there are gaps of a week or two) or they've moved to a new folder (no
    notice; the old one still lists fine). The page tells the two apart:
    if it still links to our folder, it's a gap and we fail as before
    (last week's data stays live); if it links elsewhere and that folder
    has a fresh dump, use it. The move is posted to Discord, so
    BACKUPS_FOLDER_ID can be updated to match, but each run follows the
    page by itself until then.
    """
    try:
        file_id, backup_date = newest_backup_in(BACKUPS_FOLDER_ID)
        age = backup_age_days(backup_date)
        if age <= MAX_BACKUP_AGE_DAYS:
            return file_id, backup_date
        problem = f"newest backup in Drive folder {BACKUPS_FOLDER_ID} is {backup_date} ({age}d old)"
    except Exception as e:
        problem = str(e)

    log.warning("%s; checking %s for a new folder", problem, BACKUPS_PAGE_URL)
    try:
        page_folder = folder_from_backups_page()
    except Exception as e:
        raise RuntimeError(f"{problem}, and could not read ISFDB's backups page: {e}") from e

    if page_folder == BACKUPS_FOLDER_ID:
        raise RuntimeError(
            f"{problem}; ISFDB's backups page still links to this folder, so no new dump "
            f"has been posted yet (expected roughly weekly)"
        )

    log.info("ISFDB's backups page now links to Drive folder %s", page_folder)
    try:
        file_id, backup_date = newest_backup_in(page_folder)
    except Exception as e:
        raise RuntimeError(f"{problem}; the backups page's new folder {page_folder} failed too: {e}") from e
    age = backup_age_days(backup_date)
    if age > MAX_BACKUP_AGE_DAYS:
        raise RuntimeError(
            f"{problem}; the backups page's new folder {page_folder} is no better: "
            f"newest backup there is {backup_date} ({age}d old)"
        )

    notify_discord("isfdb-refresh: ISFDB's backups have moved", {
        "old folder": BACKUPS_FOLDER_ID, "new folder": page_folder, "backup": backup_date,
        "action": "following the new folder; update BACKUPS_FOLDER_ID in refresh.py",
    }, level="warn")
    return file_id, backup_date


def extract_dump(zip_path: str, tmpdir: str) -> str:
    """ISFDB's backup download is a zip containing a single .sql file at an
    arbitrary (sometimes odd, e.g. Windows-path-shaped) internal name — pick
    the largest member rather than assuming a fixed filename."""
    with zipfile.ZipFile(zip_path) as zf:
        members = [i for i in zf.infolist() if not i.is_dir()]
        if not members:
            raise RuntimeError("backup zip is empty")
        largest = max(members, key=lambda i: i.file_size)
        log.info("extracting %s (%d bytes) from backup zip", largest.filename, largest.file_size)
        extracted_path = zf.extract(largest, path=tmpdir)
    return extracted_path


# Matches mysqldump's per-table section header comments, e.g.:
#   -- Table structure for table `authors`
#   -- Dumping data for table `authors`
_TABLE_MARKER_RE = re.compile(r"^-- (?:Table structure for table|Dumping data for table) `([^`]+)`")


def filter_unused_tables(dump_path: str, out_path: str, wanted: frozenset[str]) -> None:
    """Rewrite a mysqldump file, dropping CREATE/INSERT/LOCK/UNLOCK blocks for
    every table not in `wanted`.

    Safe by construction, not by careful semicolon-counting: mysqldump always
    emits a "-- Table structure for table `X`" / "-- Dumping data for table
    `X`" comment on its own line immediately before that table's DDL/data, so
    we only ever act on these marker lines, never try to parse statement
    boundaries inside the row data itself (which can contain arbitrary text,
    including semicolons in prose — e.g. `notes.note_note`). A table's data
    can span many physical lines (mysqldump splits large text-heavy tables
    into several INSERT statements), which is fine: we skip everything
    between one marker and the next regardless of line count.

    Earlier version also treated *any* other `--`-prefixed line as a reset
    to "keep" — meant to protect global preamble/footer content outside any
    table's section, but wrong: mysqldump wraps every marker in bare `--`
    divider lines (a blank "--" comment line immediately before and after
    each marker), so that fallback fired on the very next line after every
    marker and undid the skip decision before a single data line was
    reached. Confirmed against a real dump: filtering barely changed the
    file size (8KB of 1.6GB) when it should have dropped ~12.9M of ~26M
    rows. Fixed by only ever toggling `skip` on an actual table marker —
    the preamble is naturally kept because `skip` starts False, and the
    file's small SET-statement footer (harmless to lose on a fresh import
    into an empty database) is the only content that can be affected if
    the dump's last table happens to be unwanted.
    """
    kept_tables: set[str] = set()
    skip = False
    lines_in = lines_out = 0

    with open(dump_path, "r", encoding="utf-8", errors="replace") as fin, \
            open(out_path, "w", encoding="utf-8") as fout:
        for line in fin:
            lines_in += 1
            m = _TABLE_MARKER_RE.match(line)
            if m:
                table = m.group(1)
                skip = table not in wanted
                if not skip:
                    kept_tables.add(table)

            if not skip:
                fout.write(line)
                lines_out += 1

    missing = wanted - kept_tables
    if missing:
        raise RuntimeError(
            f"filter_unused_tables: expected tables not found in dump (dump format may "
            f"have changed): {sorted(missing)}"
        )
    log.info(
        "filtered dump: %d/%d lines kept, %d/%d wanted tables found",
        lines_out, lines_in, len(kept_tables), len(wanted),
    )


def db_conn(database: str | None = None):
    return pymysql.connect(
        host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
        database=database, autocommit=True, connect_timeout=10,
        cursorclass=pymysql.cursors.DictCursor,
    )


def import_dump(dump_path: str, target_db: str):
    conn = db_conn()
    with conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS `{target_db}`")
        cur.execute(f"CREATE DATABASE `{target_db}` DEFAULT CHARACTER SET utf8mb4")
    conn.close()

    log.info("importing dump into %s (this takes a couple of minutes)...", target_db)
    with open(dump_path, "rb") as f:
        result = subprocess.run(
            ["mariadb", "-h", DB_HOST, "-P", str(DB_PORT), "-u", DB_USER,
             f"-p{DB_PASSWORD}", "--max_allowed_packet=256M", target_db],
            stdin=f, capture_output=True, text=True,
        )
    if result.returncode != 0:
        raise RuntimeError(f"mariadb import failed: {result.stderr[-2000:]}")


def build_search_indexes(database: str):
    """FULLTEXT indexes for the /search endpoint. Not part of ISFDB's own
    dump — a plain LIKE '%...%' scan over ~2.5M rows in `titles` took 200+
    seconds (discovered in production); MATCH...AGAINST needs these to stay
    under a second. Rebuilt every refresh since each one is a fresh staging
    database with none of the previous week's indexes.

    The tables are MyISAM, whose FULLTEXT indexes skip words under
    ft_min_word_len (default 4) and a built-in list of ~550 common words —
    "Vor", "War", "Eye", "Second" were unsearchable as title words. The
    server runs with --ft_min_word_len=2 and an empty --ft_stopword_file=
    (k8s isfdb/mariadb-statefulset.yaml); an index built under other
    settings needs rebuilding (REPAIR TABLE … QUICK) to match them."""
    log.info("building search indexes on %s...", database)
    conn = db_conn(database)
    with conn.cursor() as cur:
        cur.execute(f"ALTER TABLE `{database}`.titles ADD FULLTEXT INDEX ft_title_title (title_title)")
        cur.execute(f"ALTER TABLE `{database}`.authors ADD FULLTEXT INDEX ft_author_canonical (author_canonical)")
    conn.close()


def sanity_check(database: str) -> tuple[int, int]:
    conn = db_conn(database)
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM `{database}`.titles")
        titles = cur.fetchone()["n"]
        cur.execute(f"SELECT count(*) AS n FROM `{database}`.pubs")
        pubs = cur.fetchone()["n"]
    conn.close()
    log.info("staging row counts — titles=%d pubs=%d", titles, pubs)
    if titles < MIN_TITLES or pubs < MIN_PUBS:
        raise RuntimeError(
            f"staging import looks truncated (titles={titles}, pubs={pubs}); "
            f"expected at least titles={MIN_TITLES}, pubs={MIN_PUBS} — aborting swap"
        )
    return titles, pubs


def atomic_swap(staging_db: str, live_db: str):
    old_db = f"{live_db}_old"
    conn = db_conn()
    with conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS `{old_db}`")
        cur.execute(f"CREATE DATABASE `{old_db}` DEFAULT CHARACTER SET utf8mb4")

        cur.execute(f"SHOW TABLES FROM `{live_db}`")
        live_tables = [r[f"Tables_in_{live_db}"] for r in cur.fetchall()]
        cur.execute(f"SHOW TABLES FROM `{staging_db}`")
        staging_tables = [r[f"Tables_in_{staging_db}"] for r in cur.fetchall()]

        renames = []
        for t in live_tables:
            renames.append(f"`{live_db}`.`{t}` TO `{old_db}`.`{t}`")
        for t in staging_tables:
            renames.append(f"`{staging_db}`.`{t}` TO `{live_db}`.`{t}`")

        if renames:
            cur.execute("RENAME TABLE " + ", ".join(renames))
            log.info("atomic swap complete — %d live tables archived, %d staging tables promoted",
                      len(live_tables), len(staging_tables))

        cur.execute(f"DROP DATABASE IF EXISTS `{old_db}`")
        cur.execute(f"DROP DATABASE IF EXISTS `{staging_db}`")
    conn.close()


WARM_TABLES = ("titles", "authors", "canonical_author", "pubs", "pub_content")


def warm_caches(database: str):
    """Preload both cache layers /search depends on, right after a swap, so
    the first real searches don't land on a table that's had zero queries
    against it. Two layers, two different tools — neither alone is enough
    (found live: index-only preload cut a hung >20s query to 3.7s, but a
    second, unwarmed query still took 24s):

    1. `LOAD INDEX INTO CACHE` preloads every index block (MyISAM key
       buffer) — needs key_buffer_size big enough to hold it all (see
       mariadb-statefulset.yaml in the k8s repo) or this just thrashes.
    2. A forced full scan (`COUNT(*) ... WHERE pk >= 0` — the `WHERE`
       defeats MyISAM's metadata-only COUNT(*) shortcut) reads every row
       into the OS/NFS page cache. This is the data-block equivalent of
       step 1; `CHECKSUM TABLE ... EXTENDED` looks like the obvious SQL
       tool for this but computes a real per-row hash and didn't finish in
       2 minutes on these tables — a plain scan did the same I/O in ~8s.

    Both guarantee full coverage regardless of which terms get searched
    first — unlike firing a fixed list of sample search queries, which only
    warms exactly the terms in that list."""
    log.info("warming caches for %s...", database)
    start = time.time()
    conn = db_conn(database)
    with conn.cursor() as cur:
        cur.execute(
            "LOAD INDEX INTO CACHE " + ", ".join(f"`{database}`.{t}" for t in WARM_TABLES)
        )
        for table, pk in zip(WARM_TABLES, ("title_id", "author_id", "title_id", "pub_id", "pub_id")):
            cur.execute(f"SELECT COUNT(*) FROM `{database}`.{table} WHERE {pk} >= 0")
    conn.close()
    log.info("caches warm in %.0fs", time.time() - start)


def main():
    run_start = time.time()
    log.info("checking ISFDB backups Drive folder for a new dump...")
    file_id, backup_date = find_latest_backup()
    log.info("latest 5.5-compatible backup: %s (id=%s)", backup_date, file_id)

    # Mark, 2026-08-19: the actual DB load happens well after this point
    # (import_dump/build_search_indexes/atomic_swap/warm_caches, ~20+ of
    # the ~25 total minutes) — but the run's own start time is what's
    # needed to correlate against a latency blip noticed elsewhere, and
    # by the time a completion notification could fire it's too late to
    # tell that from a report that only arrives after the fact.
    notify_discord("isfdb-refresh starting", {"backup": backup_date})

    with tempfile.TemporaryDirectory() as tmpdir:
        zip_path = os.path.join(tmpdir, "isfdb-backup.zip")
        log.info("downloading via gdown (id=%s)...", file_id)
        start = time.time()
        gdown.download(f"https://drive.google.com/uc?id={file_id}", output=zip_path, quiet=False)
        log.info("download complete in %.0fs, size=%d bytes", time.time() - start, os.path.getsize(zip_path))

        dump_path = extract_dump(zip_path, tmpdir)

        filtered_path = os.path.join(tmpdir, "isfdb-filtered.sql")
        filter_unused_tables(dump_path, filtered_path, WANTED_TABLES)
        os.remove(dump_path)  # the ~1.6GB unfiltered copy — no need to hold both

        import_dump(filtered_path, "isfdb_staging")
        build_search_indexes("isfdb_staging")
        titles, pubs = sanity_check("isfdb_staging")
        atomic_swap("isfdb_staging", "isfdb")
        warm_caches("isfdb")

    duration = time.time() - run_start
    log.info("refresh complete — mirror now at %s", backup_date)
    notify_discord("isfdb-refresh complete", {
        "backup": backup_date, "titles": titles, "pubs": pubs,
        "duration": f"{duration/60:.1f}m",
    })


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.exception("refresh failed")
        notify_discord("isfdb-refresh failed", {"error": f"{type(e).__name__}: {e}"}, level="error")
        sys.exit(1)
