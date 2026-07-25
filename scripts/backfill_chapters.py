#!/usr/bin/env python3
"""Backfill historical chapters as CBZ files, from chapter 1 upward.

Primary source is the MangaDex "One Piece Digital Colored Comics" title
(colored pages, chapters 1-763ish); anything MangaDex doesn't have — or fails
to serve — falls back to read-onepiece-manga.com (the live downloader's
source). Writes ONLY the CBZ (no PDF, preview, or meta sidecar), so the
Discord bot and Calibre uploader — which trigger off new PDFs — ignore the
backfill entirely. Output goes to --dest (default: the NAS library,
$BACKFILL_DEST or /mnt/NAS/manga/One Piece), not the local data/ volume.

MangaDex is strict about clients (https://api.mangadex.org/docs/2-limitations/):
  - global ~5 req/s per IP on api.mangadex.org  -> API limiter, 0.25 s gap
  - GET /at-home/server/{id}: 40 req/min        -> dedicated limiter, 1.6 s gap
  - genuine User-Agent required (no browser spoofing) -> honest script UA
  - 429s honor Retry-After / X-RateLimit-Retry-After
  - image fetches served by a MangaDex@Home node are reported to
    api.mangadex.network/report (success/failure telemetry), per the docs

Built for a long unattended run:
  - stops when free disk space on the destination OR the local work volume
    drops below --min-free-pct (default 5%)
  - circuit breaker: stops on 429/403 bursts, 5xx bursts, or consecutive
    chapter failures
  - resumable: chapters whose CBZ already exists are skipped, so Ctrl+C and
    re-run picks up where it left off; cumulative failure log in
    backfill_state.json
  - polite: shared politeness delay between image requests across all threads

Usage (from the repo root):
    python scripts/backfill_chapters.py --dry-run    # show the plan, no downloads
    python scripts/backfill_chapters.py --limit 3    # small test run
    python scripts/backfill_chapters.py              # the real thing (use tmux)
"""

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

# Make `onepiece` importable when run straight from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from onepiece.cbz import images_to_cbz
from onepiece.downloader import MangaDownloader
from onepiece.storage import Storage

MD_TITLE_ID = "a2c1d849-af05-4bbc-b2a7-866ebb10331f"  # One Piece Digital Colored Comics
MD_API = "https://api.mangadex.org"
MD_REPORT_URL = "https://api.mangadex.network/report"
# MangaDex requires a genuine (non-browser-spoofed) User-Agent.
MD_USER_AGENT = "onepiece-dl-backfill/1.0 (personal archival script)"
# The fallback scraper site needs a browser UA or it serves junk.
SITE_USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# TOC hrefs on the fallback site come in three shapes: bare
# ("...-chapter-1044/"), title-suffixed ("...-chapter-1180-omen/"), and ".5"
# specials ("...-chapter-1000-5/"). Group 2 only matches an all-digit suffix,
# which marks a special; a title suffix must start with a letter.
_TOC_CHAPTER_RE = re.compile(
    r"one-piece(?:-manga)?-chapter-(\d+)(?:-(\d+))?(?:-[a-z][^/]*)?/?$",
    re.IGNORECASE)
_CBZ_NAME_RE = re.compile(r"one piece - (\d+)\.cbz$", re.IGNORECASE)

_PRINT_LOCK = threading.Lock()


def log(msg):
    with _PRINT_LOCK:
        print(msg, flush=True)


class RateLimiter:
    """Enforces a minimum gap between requests across all threads, plus a
    global cooldown (used when a 429's Retry-After arrives)."""

    def __init__(self, delay):
        self.delay = delay
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self, stop_event):
        """Block until this thread may send a request. False if stopping."""
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next_at:
                    self._next_at = now + self.delay
                    return True
                pause = self._next_at - now
            if stop_event.wait(min(pause, 1.0)):
                return False

    def cooldown(self, seconds):
        with self._lock:
            self._next_at = max(self._next_at, time.monotonic() + seconds)


class CircuitBreaker:
    """Shared stop flag, tripped by source-health signals, the disk guard, or
    Ctrl+C. Workers poll .stop between requests so shutdown is quick."""

    MAX_REJECTIONS = 5           # 429/403 responses inside the rolling window
    REJECTION_WINDOW = 600.0     # seconds
    MAX_SERVER_ERRORS = 10       # 5xx responses inside the rolling window
    SERVER_ERROR_WINDOW = 300.0  # seconds
    MAX_CONSECUTIVE_FAILURES = 4  # whole-chapter failures back to back

    def __init__(self):
        self.stop = threading.Event()
        self.reason = None
        self._lock = threading.Lock()
        self._rejections = deque()
        self._server_errors = deque()
        self._consecutive_failures = 0

    def trip(self, reason):
        with self._lock:
            if self.reason is None:
                self.reason = reason
        self.stop.set()

    def _push_windowed(self, dq, window):
        now = time.monotonic()
        dq.append(now)
        while dq and now - dq[0] > window:
            dq.popleft()
        return len(dq)

    def record_status(self, code):
        if code in (429, 403):
            with self._lock:
                count = self._push_windowed(self._rejections, self.REJECTION_WINDOW)
            log(f"!! source returned {code} "
                f"({count}/{self.MAX_REJECTIONS} tolerated per {int(self.REJECTION_WINDOW)}s)")
            if count >= self.MAX_REJECTIONS:
                self.trip(f"source rejecting requests ({count}x 429/403 "
                          f"in {int(self.REJECTION_WINDOW)}s)")
        elif code >= 500:
            with self._lock:
                count = self._push_windowed(self._server_errors, self.SERVER_ERROR_WINDOW)
            if count >= self.MAX_SERVER_ERRORS:
                self.trip(f"source erroring ({count}x 5xx "
                          f"in {int(self.SERVER_ERROR_WINDOW)}s)")

    def record_chapter(self, ok):
        with self._lock:
            self._consecutive_failures = 0 if ok else self._consecutive_failures + 1
            count = self._consecutive_failures
        if count >= self.MAX_CONSECUTIVE_FAILURES:
            self.trip(f"{count} consecutive chapter failures")


def _retry_after_seconds(resp):
    """Cooldown from a 429's headers. Retry-After is delta seconds;
    X-RateLimit-Retry-After is a UTC epoch. Clamped to [1, 120], default 60."""
    raw = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Retry-After")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 60.0
    if value > 1e9:  # epoch timestamp
        value -= time.time()
    return min(max(value, 1.0), 120.0)


def http_get(session, url, limiters, breaker, params=None):
    """GET with rate limiting (all limiters must clear), retries with backoff,
    and breaker reporting. Returns the Response on HTTP 200, else None."""
    for attempt in range(3):
        if breaker.stop.is_set():
            return None
        for limiter in limiters:
            if not limiter.wait(breaker.stop):
                return None
        try:
            resp = session.get(url, params=params, timeout=(10, 30))
        except requests.RequestException:
            resp = None
        if resp is not None:
            if resp.status_code == 200:
                return resp
            breaker.record_status(resp.status_code)
            if resp.status_code == 429:
                pause = _retry_after_seconds(resp)
                for limiter in limiters:
                    limiter.cooldown(pause)
            elif 400 <= resp.status_code < 500:
                # Other client errors won't improve on retry.
                return None
        if attempt < 2:
            if breaker.stop.wait(2 ** (attempt + 1)):
                return None
    return None


# ---------------------------------------------------------------------------
# Source: MangaDex (primary)
# ---------------------------------------------------------------------------

def fetch_md_chapter_map(session, api_limiter, breaker):
    """Paginate the title's chapter feed -> {chapter_int: chapter_id}.
    External-only entries (hosted elsewhere, zero pages) are skipped, as are
    non-integer chapter numbers. Returns None if the feed can't be fetched."""
    chapters = {}
    offset = 0
    while True:
        resp = http_get(session, f"{MD_API}/manga/{MD_TITLE_ID}/feed",
                        [api_limiter], breaker,
                        params={"limit": 500, "offset": offset,
                                "translatedLanguage[]": "en",
                                "order[chapter]": "asc"})
        if resp is None:
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        data = payload.get("data") or []
        for entry in data:
            attrs = entry.get("attributes") or {}
            if attrs.get("externalUrl"):
                continue
            try:
                num = float(attrs.get("chapter") or "")
            except ValueError:
                continue
            if num != int(num):
                continue
            chapters.setdefault(int(num), entry["id"])
        offset += len(data)
        if not data or offset >= payload.get("total", 0):
            return chapters


def md_image_urls(session, chapter_id, api_limiter, athome_limiter, breaker):
    """Resolve a chapter's page URLs via /at-home/server (40 req/min limit —
    athome_limiter paces this). Returns a list of URLs or None."""
    resp = http_get(session, f"{MD_API}/at-home/server/{chapter_id}",
                    [api_limiter, athome_limiter], breaker)
    if resp is None:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    base = payload.get("baseUrl")
    block = payload.get("chapter") or {}
    file_hash, files = block.get("hash"), block.get("data") or []
    if not (base and file_hash and files):
        return None
    return [f"{base}/data/{file_hash}/{name}" for name in files]


def md_report(session, url, success, byte_len, duration_ms, cached):
    """Tell MangaDex how a MD@Home-served image fetch went (required client
    etiquette for node-served images; uploads.mangadex.org needs no report).
    Best effort — never raises, never retries."""
    if "uploads.mangadex.org" in url:
        return
    try:
        session.post(MD_REPORT_URL, json={
            "url": url, "success": success, "bytes": byte_len,
            "duration": duration_ms, "cached": cached,
        }, timeout=5)
    except requests.RequestException:
        pass


# ---------------------------------------------------------------------------
# Source: read-onepiece-manga.com (fallback)
# ---------------------------------------------------------------------------

def fetch_toc_map(session, toc_url, limiter, breaker):
    """One TOC fetch -> ({chapter_int: url}, [specials]). When a chapter has
    several links, the bare '...-chapter-<n>/' slug wins."""
    resp = http_get(session, toc_url, [limiter], breaker)
    if resp is None:
        return None, []
    soup = BeautifulSoup(resp.content, "html.parser")
    chapters, specials = {}, []
    for link in soup.find_all("a", href=True):
        m = _TOC_CHAPTER_RE.search(link["href"])
        if not m:
            continue
        if m.group(2):
            specials.append(f"{m.group(1)}.{m.group(2)}")
            continue
        ch = int(m.group(1))
        bare = re.search(r"chapter-\d+/?$", link["href"]) is not None
        if ch not in chapters or bare:
            chapters[ch] = link["href"]
    return chapters, sorted(set(specials))


def find_site_images(session, url, dl, limiter, breaker):
    """Image URLs from a fallback-site chapter page, in reading order, after
    the repo's domain filter."""
    resp = http_get(session, url, [limiter], breaker)
    if resp is None:
        return None
    soup = BeautifulSoup(resp.content, "html.parser")
    seen, images = set(), []
    for img in soup.find_all("img", src=True):
        src = img["src"].strip()
        if src.startswith("http") and src not in seen:
            seen.add(src)
            images.append(src)
    for meta in soup.find_all("meta", attrs={"property": "og:image"}):
        src = meta.get("content", "").strip()
        if src.startswith("http") and src not in seen:
            seen.add(src)
            images.append(src)
    return [u for u in images if dl.is_allowed(u)]


# Some eras of the fallback site reference image CDNs that no longer exist in
# DNS (e.g. the mangaclash.com subdomains around chapters 1140-1169).
# Resolving each host once up front fails those chapters in milliseconds
# instead of burning retries per image.
_DNS_LOCK = threading.Lock()
_DNS_CACHE = {}


def host_resolves(url):
    host = urlsplit(url).hostname
    if not host:
        return False
    with _DNS_LOCK:
        if host in _DNS_CACHE:
            return _DNS_CACHE[host]
    try:
        socket.getaddrinfo(host, 443)
        ok = True
    except OSError:
        ok = False
    with _DNS_LOCK:
        _DNS_CACHE[host] = ok
    return ok


def _looks_like_image(resp):
    ctype = resp.headers.get("Content-Type", "").lower()
    if "text/html" in ctype:
        return False
    if ctype.startswith("image/"):
        return len(resp.content) > 0
    # Some CDNs serve octet-stream; accept anything plausibly page-sized.
    return len(resp.content) > 1024


def free_pct(path):
    usage = shutil.disk_usage(path)
    return usage.free / usage.total * 100.0


class ChapterResult:
    def __init__(self, status, detail="", pages=0, size=0, source="",
                 breaker_exempt=False):
        self.status = status  # "ok" | "failed"
        self.detail = detail
        self.pages = pages
        self.size = size
        self.source = source  # "md" | "site" | ""
        # True for permanent per-chapter conditions (dead image CDN) that say
        # nothing about source health and must not trip the circuit breaker.
        self.breaker_exempt = breaker_exempt


class Context:
    """Everything a worker needs, bundled once in main()."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def _fetch_pages(ctx, session, images, work_dir, ch, report_md=False):
    """Download image URLs into work_dir. Returns (paths, failed_count)."""
    paths, failed = [], 0
    for i, image_url in enumerate(images, start=1):
        if ctx.breaker.stop.is_set():
            return None, failed
        started = time.monotonic()
        resp = http_get(session, image_url, [ctx.img_limiter], ctx.breaker)
        duration_ms = int((time.monotonic() - started) * 1000)
        good = resp is not None and _looks_like_image(resp)
        if report_md:
            md_report(session, image_url, good,
                      len(resp.content) if resp is not None else 0,
                      duration_ms,
                      bool(resp is not None and "HIT" in resp.headers.get("X-Cache", "")))
        if not good:
            failed += 1
            continue
        ext = os.path.splitext(image_url)[1].split("?")[0]
        if ext.lower() not in (".jpg", ".jpeg", ".png"):
            ext = ".jpeg"
        path = os.path.join(work_dir, f"{ch}_{i}{ext}")
        with open(path, "wb") as f:
            f.write(resp.content)
        paths.append(path)
    return paths, failed


def _finish_cbz(ctx, ch, cbz_path, paths, images, source):
    if len(paths) < 6 or len(paths) < 0.8 * len(images):
        return ChapterResult("failed",
                             f"{len(paths)}/{len(images)} pages downloaded",
                             source=source)
    if ctx.breaker.stop.is_set():
        return ChapterResult("failed", "aborted (stopping)", source=source)
    low = min(free_pct(os.path.dirname(cbz_path)), free_pct(ctx.work_root))
    if low < ctx.min_free_pct:
        ctx.breaker.trip(f"disk below {ctx.min_free_pct}% free")
        return ChapterResult("failed", "disk full", source=source)
    # images_to_cbz prints its own "CBZ saved" line; holding the print lock
    # while swallowing stdout keeps it from interleaving with our output.
    with _PRINT_LOCK, contextlib.redirect_stdout(io.StringIO()):
        images_to_cbz(paths, cbz_path)
    return ChapterResult("ok", pages=len(paths),
                         size=os.path.getsize(cbz_path), source=source)


def download_from_md(ctx, ch, cbz_path, work_dir):
    images = md_image_urls(ctx.md_session, ctx.md_map[ch],
                           ctx.api_limiter, ctx.athome_limiter, ctx.breaker)
    if not images:
        return ChapterResult("failed", "at-home server gave no pages", source="md")
    paths, _ = _fetch_pages(ctx, ctx.md_session, images, work_dir, ch,
                            report_md=True)
    if paths is None:
        return ChapterResult("failed", "aborted (stopping)", source="md")
    return _finish_cbz(ctx, ch, cbz_path, paths, images, "md")


def download_from_site(ctx, ch, cbz_path, work_dir):
    images = find_site_images(ctx.site_session, ctx.toc_map[ch], ctx.dl,
                              ctx.img_limiter, ctx.breaker)
    if images is None:
        return ChapterResult("failed", "chapter page fetch failed", source="site")
    if len(images) <= 5:
        return ChapterResult("failed",
                             f"only {len(images)} images after filtering",
                             source="site")
    dead_hosts = {urlsplit(u).hostname for u in images if not host_resolves(u)}
    images = [u for u in images if urlsplit(u).hostname not in dead_hosts]
    if len(images) <= 5:
        return ChapterResult(
            "failed", f"image host dead (no DNS): {', '.join(sorted(dead_hosts))}",
            source="site", breaker_exempt=True)
    paths, _ = _fetch_pages(ctx, ctx.site_session, images, work_dir, ch)
    if paths is None:
        return ChapterResult("failed", "aborted (stopping)", source="site")
    return _finish_cbz(ctx, ch, cbz_path, paths, images, "site")


def download_chapter(ctx, ch, cbz_path):
    """Try MangaDex first, then the fallback site. Never writes a PDF."""
    work_dir = os.path.join(ctx.work_root, f"backfill_{ch}")
    os.makedirs(work_dir, exist_ok=True)
    attempts = []
    try:
        if ch in ctx.md_map:
            result = download_from_md(ctx, ch, cbz_path, work_dir)
            if result.status == "ok" or "aborted" in result.detail:
                return result
            attempts.append(result)
        if ch in ctx.toc_map and not ctx.breaker.stop.is_set():
            shutil.rmtree(work_dir, ignore_errors=True)  # drop partial MD pages
            os.makedirs(work_dir, exist_ok=True)
            result = download_from_site(ctx, ch, cbz_path, work_dir)
            if result.status == "ok" or "aborted" in result.detail:
                return result
            attempts.append(result)
        if not attempts:
            return ChapterResult("failed", "not offered by any source")
        detail = "; ".join(f"{r.source}: {r.detail}" for r in attempts)
        # Only exempt from the breaker if every attempt was an exempt condition.
        exempt = all(r.breaker_exempt for r in attempts)
        return ChapterResult("failed", detail, breaker_exempt=exempt)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


class StateFile:
    """Progress report at <storage>/backfill_state.json. Resume authority is
    the CBZ files themselves — this is for humans checking on a long run.

    The "failed" map is cumulative across runs: a chapter stays listed (with
    reason and timestamp) until some later run downloads it successfully."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        prior_failed = {}
        try:
            with open(path) as f:
                old = json.load(f)
            for ch, info in old.get("failed", {}).items():
                if isinstance(info, str):  # pre-cumulative schema
                    info = {"reason": info, "at": old.get("updated_at")}
                prior_failed[ch] = info
        except (OSError, ValueError):
            pass
        self.data = {
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "updated_at": None,
            "ok_this_run": 0,
            "failed": prior_failed,
            "missing_from_sources": [],
            "skipped_specials": [],
            "last_stop_reason": None,
        }

    def update(self, **fields):
        with self._lock:
            for key, value in fields.items():
                self.data[key] = value
            self.data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)

    def record(self, ch, result):
        with self._lock:
            if result.status == "ok":
                self.data["ok_this_run"] += 1
                self.data["failed"].pop(str(ch), None)
            else:
                self.data["failed"][str(ch)] = {
                    "reason": result.detail,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
        self.update()


def cbz_chapters_in(directory):
    """Chapter numbers of 'one piece - <n>.cbz' files in a directory."""
    return {int(m.group(1)) for name in os.listdir(directory)
            if (m := _CBZ_NAME_RE.match(name))}


def clean_stale_artifacts(dest_dir, work_root):
    for name in os.listdir(dest_dir):
        if name.endswith(".cbz.tmp"):
            os.remove(os.path.join(dest_dir, name))
    for name in os.listdir(work_root):
        path = os.path.join(work_root, name)
        if name.startswith("backfill_") and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)


def human_mb(nbytes):
    if nbytes >= 1e9:
        return f"{nbytes / 1e9:.1f} GB"
    return f"{nbytes / 1e6:.1f} MB"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--storage", default=os.environ.get("ONEPIECE_STORAGE", "data"),
                        help="storage root (default: $ONEPIECE_STORAGE or ./data)")
    parser.add_argument("--dest",
                        default=os.environ.get("BACKFILL_DEST", "/mnt/NAS/manga/One Piece"),
                        help="directory the CBZ files are written to "
                             "(default: $BACKFILL_DEST or /mnt/NAS/manga/One Piece)")
    parser.add_argument("--workers", type=int, default=3,
                        help="concurrent chapter downloads (default: 3)")
    parser.add_argument("--start", type=int, default=1,
                        help="first chapter to fetch (default: 1)")
    parser.add_argument("--end", type=int, default=None,
                        help="last chapter to fetch (default: lowest local CBZ - 1)")
    parser.add_argument("--min-free-pct", type=float, default=5.0,
                        help="stop when free disk %% drops below this (default: 5)")
    parser.add_argument("--delay", type=float, default=0.5,
                        help="min seconds between any two image requests (default: 0.5)")
    parser.add_argument("--limit", type=int, default=None,
                        help="only attempt this many chapters (for testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the plan without downloading anything")
    args = parser.parse_args(argv)

    storage = Storage(root=args.storage)
    dl = MangaDownloader(storage=storage)
    breaker = CircuitBreaker()
    img_limiter = RateLimiter(args.delay)
    api_limiter = RateLimiter(0.25)     # api.mangadex.org global: ~5 req/s/IP
    athome_limiter = RateLimiter(1.6)   # /at-home/server: 40 req/min

    md_session = requests.Session()
    md_session.headers["User-Agent"] = MD_USER_AGENT
    site_session = requests.Session()
    site_session.headers["User-Agent"] = SITE_USER_AGENT

    os.makedirs(args.dest, exist_ok=True)
    # Page images are transient; keep them off the (root-owned) data/work dir.
    work_root = os.path.join(tempfile.gettempdir(), "onepiece_backfill")
    os.makedirs(work_root, exist_ok=True)
    local_chapters = cbz_chapters_in(storage.cbz_dir)
    dest_chapters = cbz_chapters_in(args.dest)

    def dest_cbz(ch):
        return os.path.join(args.dest, f"one piece - {ch}.cbz")

    end = args.end
    if end is None:
        # The live library defines the top of the backfill range so the
        # default stays stable across resumes.
        if not local_chapters:
            log("No local CBZ files found; use --end to pick the last chapter.")
            return 1
        end = min(local_chapters) - 1
    if args.start > end:
        log(f"Nothing to do: start ({args.start}) is above end ({end}).")
        return 0

    log("Fetching MangaDex colored-comics chapter list ...")
    md_map = fetch_md_chapter_map(md_session, api_limiter, breaker)
    if md_map is None:
        log("!! MangaDex feed unavailable — continuing with the fallback site only.")
        md_map = {}
    log(f"Fetching fallback table of contents from {dl.TABLE_OF_CONTENTS_URL} ...")
    toc_map, specials = fetch_toc_map(site_session, dl.TABLE_OF_CONTENTS_URL,
                                      img_limiter, breaker)
    if toc_map is None:
        log("!! Fallback site TOC unavailable — continuing with MangaDex only.")
        toc_map = {}
    if not md_map and not toc_map:
        log("No source available; aborting.")
        return 1

    have = local_chapters | dest_chapters
    wanted = list(range(args.start, end + 1))  # ascending: 1, 2, 3, ...
    already = [ch for ch in wanted if ch in have]
    missing = [ch for ch in wanted
               if ch not in md_map and ch not in toc_map and ch not in have]
    worklist = [ch for ch in wanted
                if ch not in have and (ch in md_map or ch in toc_map)]
    if args.limit is not None:
        worklist = worklist[:args.limit]
    from_md = sum(1 for ch in worklist if ch in md_map)

    # Disk math up front so a run that can't finish is no surprise.
    usage = shutil.disk_usage(args.dest)
    reserve = usage.total * args.min_free_pct / 100.0
    usable = max(0, usage.free - reserve)
    # Colored MangaDex chapters run much larger than the fallback site's
    # grayscale ones; rough per-chapter figures from observed downloads.
    est = from_md * 25e6 + (len(worklist) - from_md) * 8e6

    log(f"MangaDex colored: {len(md_map)} chapters "
        f"(up to ch {max(md_map) if md_map else 0}); "
        f"fallback site: {len(toc_map)} chapters"
        + (f" (skipping specials: {', '.join(specials)})" if specials else ""))
    log(f"Range {args.start} -> {end} ascending: {len(worklist)} to download "
        f"({from_md} colored via MangaDex, {len(worklist) - from_md} via fallback), "
        f"{len(already)} already present"
        + (f", {len(missing)} offered by no source: {missing}" if missing else ""))
    log(f"Writing CBZs to: {args.dest}")
    log(f"Dest disk: {human_mb(usage.free)} free ({free_pct(args.dest):.1f}%), "
        f"{human_mb(usable)} usable above the {args.min_free_pct}% floor; "
        f"rough estimate {human_mb(est)}. "
        f"Local work volume: {free_pct(work_root):.1f}% free.")
    if est > usable:
        log("!! Not enough space for the whole range — the run will stop at "
            "the disk floor. Free space and re-run to resume.")
    if args.dry_run:
        log("(dry run — nothing downloaded)")
        return 0
    if not worklist:
        log("Nothing to download.")
        return 0

    clean_stale_artifacts(args.dest, work_root)
    state = StateFile(os.path.join(storage.root, "backfill_state.json"))
    state.update(missing_from_sources=missing, skipped_specials=specials,
                 dest=args.dest, range={"start": args.start, "end": end},
                 total=len(worklist))

    ctx = Context(breaker=breaker, img_limiter=img_limiter,
                  api_limiter=api_limiter, athome_limiter=athome_limiter,
                  md_session=md_session, site_session=site_session,
                  md_map=md_map, toc_map=toc_map, dl=dl,
                  work_root=work_root, min_free_pct=args.min_free_pct)

    def on_sigint(signum, frame):
        if breaker.stop.is_set():
            os._exit(130)
        log("\n^C — aborting in-flight chapters "
            "(press Ctrl+C again to force quit)")
        breaker.trip("interrupted (Ctrl+C)")

    signal.signal(signal.SIGINT, on_sigint)

    started = time.monotonic()
    done = ok = failed = 0
    bytes_written = 0
    total = len(worklist)
    pending = deque(worklist)
    in_flight = {}

    def handle(future, ch):
        nonlocal done, ok, failed, bytes_written
        try:
            result = future.result()
        except Exception as e:  # a bug, not a download error — still keep going
            result = ChapterResult("failed", f"unexpected error: {e}")
        done += 1
        if result.status == "ok":
            ok += 1
            bytes_written += result.size
            log(f"[{done:>4}/{total}] ch {ch:<5} ok    {result.pages:>3} pages  "
                f"{human_mb(result.size):>8}  {result.source:<4}  "
                f"free {free_pct(args.dest):.1f}%")
        else:
            failed += 1
            log(f"[{done:>4}/{total}] ch {ch:<5} FAIL  {result.detail}")
        if not result.breaker_exempt:
            breaker.record_chapter(result.status == "ok")
        state.record(ch, result)
        if done % 25 == 0:
            minutes = (time.monotonic() - started) / 60
            log(f"-- {ok} ok, {failed} failed | {human_mb(bytes_written)} written | "
                f"free {free_pct(args.dest):.1f}% | {minutes:.0f} min elapsed")

    executor = ThreadPoolExecutor(max_workers=args.workers)
    try:
        while (pending or in_flight) and not breaker.stop.is_set():
            while (pending and len(in_flight) <= args.workers
                   and not breaker.stop.is_set()):
                if min(free_pct(args.dest), free_pct(work_root)) < args.min_free_pct:
                    breaker.trip(f"disk below {args.min_free_pct}% free")
                    break
                ch = pending.popleft()
                fut = executor.submit(download_chapter, ctx, ch, dest_cbz(ch))
                in_flight[fut] = ch
            if not in_flight:
                break
            finished, _ = wait(in_flight, timeout=1.0, return_when=FIRST_COMPLETED)
            for fut in finished:
                handle(fut, in_flight.pop(fut))
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        for fut, ch in list(in_flight.items()):
            if fut.done() and not fut.cancelled():
                handle(fut, ch)
        reason = breaker.reason or "completed"
        state.update(last_stop_reason=reason)
        minutes = (time.monotonic() - started) / 60
        log(f"\nStopped: {reason}")
        log(f"{ok} ok, {failed} failed, {done}/{total} attempted | "
            f"{human_mb(bytes_written)} written | {minutes:.0f} min | "
            f"free {free_pct(args.dest):.1f}%")
        if done < total or failed:
            log("Re-run the same command to resume — existing CBZs are skipped.")

    return 0 if breaker.reason in (None, "completed") and not failed else 1


if __name__ == "__main__":
    sys.exit(main())
