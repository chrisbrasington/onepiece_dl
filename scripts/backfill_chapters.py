#!/usr/bin/env python3
"""Backfill historical chapters as CBZ files, newest-missing first, down to 1.

Downloads every chapter below the lowest one already in the library and writes
ONLY the CBZ (no PDF, preview, or meta sidecar), so the Discord bot and Calibre
uploader — which trigger off new PDFs — ignore the backfill entirely. Output
goes to --dest (default: the NAS library, $BACKFILL_DEST or
/mnt/NAS/manga/One Piece), not the local data/ volume.

Built for a long unattended run:
  - stops when free disk space on the destination OR the local work volume
    drops below --min-free-pct (default 5%)
  - circuit breaker: stops on 429/403s, 5xx bursts, or consecutive failures
  - resumable: chapters whose CBZ already exists are skipped, so Ctrl+C and
    re-run picks up where it left off; progress report in backfill_state.json
  - polite: one shared session, browser UA, global --delay between requests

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
from urllib.parse import urlsplit
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import requests
from bs4 import BeautifulSoup

# Make `onepiece` importable when run straight from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from onepiece.cbz import images_to_cbz
from onepiece.downloader import MangaDownloader
from onepiece.storage import Storage

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# TOC hrefs come in three shapes: bare ("...-chapter-1044/"), title-suffixed
# ("...-chapter-1180-omen/"), and ".5" specials ("...-chapter-1000-5/"). Group 2
# only matches an all-digit suffix, which marks a special; a title suffix must
# start with a letter.
_TOC_CHAPTER_RE = re.compile(
    r"one-piece(?:-manga)?-chapter-(\d+)(?:-(\d+))?(?:-[a-z][^/]*)?/?$",
    re.IGNORECASE)
_CBZ_NAME_RE = re.compile(r"one piece - (\d+)\.cbz$", re.IGNORECASE)

_PRINT_LOCK = threading.Lock()


def log(msg):
    with _PRINT_LOCK:
        print(msg, flush=True)


class RateLimiter:
    """Enforces a minimum gap between any two HTTP requests across all threads,
    plus a global cooldown (used after a 429)."""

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

    MAX_REJECTIONS = 3          # total 429/403 responses in the run
    MAX_SERVER_ERRORS = 10      # 5xx responses inside the rolling window
    SERVER_ERROR_WINDOW = 300.0  # seconds
    MAX_CONSECUTIVE_FAILURES = 4  # whole-chapter failures back to back
    REJECTION_COOLDOWN = 60.0   # pause after a 429 before the next request

    def __init__(self, limiter):
        self.stop = threading.Event()
        self.reason = None
        self._limiter = limiter
        self._lock = threading.Lock()
        self._rejections = 0
        self._server_errors = deque()
        self._consecutive_failures = 0

    def trip(self, reason):
        with self._lock:
            if self.reason is None:
                self.reason = reason
        self.stop.set()

    def record_status(self, code):
        if code in (429, 403):
            if code == 429:
                self._limiter.cooldown(self.REJECTION_COOLDOWN)
            with self._lock:
                self._rejections += 1
                count = self._rejections
            log(f"!! source returned {code} ({count}/{self.MAX_REJECTIONS} tolerated)")
            if count >= self.MAX_REJECTIONS:
                self.trip(f"source rejecting requests ({count}x 429/403)")
        elif code >= 500:
            now = time.monotonic()
            with self._lock:
                self._server_errors.append(now)
                while self._server_errors and now - self._server_errors[0] > self.SERVER_ERROR_WINDOW:
                    self._server_errors.popleft()
                count = len(self._server_errors)
            if count >= self.MAX_SERVER_ERRORS:
                self.trip(f"source erroring ({count}x 5xx in {int(self.SERVER_ERROR_WINDOW)}s)")

    def record_chapter(self, ok):
        with self._lock:
            self._consecutive_failures = 0 if ok else self._consecutive_failures + 1
            count = self._consecutive_failures
        if count >= self.MAX_CONSECUTIVE_FAILURES:
            self.trip(f"{count} consecutive chapter failures")


def http_get(session, url, limiter, breaker):
    """GET with rate limiting, retries with backoff, and breaker reporting.
    Returns the Response on HTTP 200, else None."""
    for attempt in range(3):
        if breaker.stop.is_set() or not limiter.wait(breaker.stop):
            return None
        try:
            resp = session.get(url, timeout=(10, 30))
        except requests.RequestException:
            resp = None
        if resp is not None:
            if resp.status_code == 200:
                return resp
            breaker.record_status(resp.status_code)
            # Client errors other than rate-limiting won't improve on retry.
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                return None
        if attempt < 2:
            if breaker.stop.wait(2 ** (attempt + 1)):
                return None
    return None


def fetch_toc_map(session, toc_url, limiter, breaker):
    """One TOC fetch -> {chapter_int: url}. '.5' specials are skipped. When a
    chapter has several links, the bare '...-chapter-<n>/' slug wins."""
    resp = http_get(session, toc_url, limiter, breaker)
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


def find_chapter_images(session, url, dl, limiter, breaker):
    """Image URLs for a chapter page, in reading order, after the domain
    filter. Unlike the live downloader's find_images, the >5 sanity check is
    applied AFTER filtering (the caller does it) so junk images can't pad an
    error page past the threshold."""
    resp = http_get(session, url, limiter, breaker)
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


# Some eras of the site reference image CDNs that no longer exist in DNS
# (e.g. the mangaclash.com subdomains around chapters 1140-1169). Resolving
# each host once up front fails those chapters in milliseconds instead of
# burning retries per image, and keeps them from tripping the circuit breaker.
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
    def __init__(self, status, detail="", pages=0, size=0, breaker_exempt=False):
        self.status = status  # "ok" | "failed"
        self.detail = detail
        self.pages = pages
        self.size = size
        # True for permanent per-chapter conditions (dead image CDN) that say
        # nothing about source health and must not trip the circuit breaker.
        self.breaker_exempt = breaker_exempt


def download_chapter(ch, url, cbz_path, session, work_root, dl, limiter, breaker,
                     min_free_pct):
    """Fetch one chapter's pages into a private work dir and zip them into the
    CBZ at cbz_path. Never writes a PDF/preview/meta. Aborts between pages on
    stop."""
    work_dir = os.path.join(work_root, f"backfill_{ch}")
    os.makedirs(work_dir, exist_ok=True)
    try:
        images = find_chapter_images(session, url, dl, limiter, breaker)
        if images is None:
            return ChapterResult("failed", "chapter page fetch failed")
        if len(images) <= 5:
            return ChapterResult("failed", f"only {len(images)} images after filtering")

        dead_hosts = {urlsplit(u).hostname for u in images if not host_resolves(u)}
        images = [u for u in images if urlsplit(u).hostname not in dead_hosts]
        if len(images) <= 5:
            return ChapterResult(
                "failed", f"image host dead (no DNS): {', '.join(sorted(dead_hosts))}",
                breaker_exempt=True)

        paths, failed_pages = [], 0
        for i, image_url in enumerate(images, start=1):
            if breaker.stop.is_set():
                return ChapterResult("failed", "aborted (stopping)")
            resp = http_get(session, image_url, limiter, breaker)
            if resp is None or not _looks_like_image(resp):
                failed_pages += 1
                continue
            ext = os.path.splitext(image_url)[1].split("?")[0]
            if ext.lower() not in (".jpg", ".jpeg", ".png"):
                ext = ".jpeg"
            path = os.path.join(work_dir, f"{ch}_{i}{ext}")
            with open(path, "wb") as f:
                f.write(resp.content)
            paths.append(path)

        if len(paths) < 6 or failed_pages > 0.2 * len(images):
            return ChapterResult(
                "failed", f"{len(paths)}/{len(images)} pages downloaded")
        if breaker.stop.is_set():
            return ChapterResult("failed", "aborted (stopping)")
        low = min(free_pct(os.path.dirname(cbz_path)), free_pct(work_root))
        if low < min_free_pct:
            breaker.trip(f"disk below {min_free_pct}% free")
            return ChapterResult("failed", "disk full")

        # images_to_cbz prints its own "CBZ saved" line; holding the print lock
        # while swallowing stdout keeps it from interleaving with our output.
        with _PRINT_LOCK, contextlib.redirect_stdout(io.StringIO()):
            images_to_cbz(paths, cbz_path)
        return ChapterResult("ok", pages=len(paths), size=os.path.getsize(cbz_path))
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
            "missing_from_toc": [],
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
    parser.add_argument("--start", type=int, default=None,
                        help="highest chapter to fetch (default: lowest local CBZ - 1)")
    parser.add_argument("--end", type=int, default=1,
                        help="lowest chapter to fetch (default: 1)")
    parser.add_argument("--min-free-pct", type=float, default=5.0,
                        help="stop when free disk %% drops below this (default: 5)")
    parser.add_argument("--delay", type=float, default=0.5,
                        help="min seconds between any two requests (default: 0.5)")
    parser.add_argument("--limit", type=int, default=None,
                        help="only attempt this many chapters (for testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the plan without downloading anything")
    args = parser.parse_args(argv)

    storage = Storage(root=args.storage)
    dl = MangaDownloader(storage=storage)
    limiter = RateLimiter(args.delay)
    breaker = CircuitBreaker(limiter)

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    os.makedirs(args.dest, exist_ok=True)
    # Page images are transient; keep them off the (root-owned) data/work dir.
    work_root = os.path.join(tempfile.gettempdir(), "onepiece_backfill")
    os.makedirs(work_root, exist_ok=True)
    local_chapters = cbz_chapters_in(storage.cbz_dir)
    dest_chapters = cbz_chapters_in(args.dest)

    def dest_cbz(ch):
        return os.path.join(args.dest, f"one piece - {ch}.cbz")

    start = args.start
    if start is None:
        # The live library defines "lowest we have" so the default range stays
        # stable across resumes; holes are handled by the skip-existing check.
        if not local_chapters:
            log("No local CBZ files found; use --start to pick a starting chapter.")
            return 1
        start = min(local_chapters) - 1
    if start < args.end:
        log(f"Nothing to do: start ({start}) is below end ({args.end}).")
        return 0

    log(f"Fetching table of contents from {dl.TABLE_OF_CONTENTS_URL} ...")
    toc, specials = fetch_toc_map(session, dl.TABLE_OF_CONTENTS_URL, limiter, breaker)
    if toc is None:
        log("Could not fetch the table of contents; aborting.")
        return 1

    have = local_chapters | dest_chapters
    wanted = list(range(start, args.end - 1, -1))
    already = [ch for ch in wanted if ch in have]
    missing_from_toc = [ch for ch in wanted if ch not in toc and ch not in have]
    worklist = [ch for ch in wanted if ch in toc and ch not in have]
    if args.limit is not None:
        worklist = worklist[:args.limit]

    # Disk math up front so a run that can't finish is no surprise.
    usage = shutil.disk_usage(args.dest)
    reserve = usage.total * args.min_free_pct / 100.0
    usable = max(0, usage.free - reserve)
    sizes = [os.path.getsize(os.path.join(storage.cbz_dir, n))
             for n in os.listdir(storage.cbz_dir) if n.endswith(".cbz")]
    avg = sum(sizes) / len(sizes) if sizes else 7e6
    est = avg * len(worklist)

    log(f"TOC: {len(toc)} chapters listed"
        + (f" (skipping specials: {', '.join(specials)})" if specials else ""))
    log(f"Range {start} -> {args.end}: {len(worklist)} to download, "
        f"{len(already)} already present"
        + (f", {len(missing_from_toc)} not in TOC: {missing_from_toc}" if missing_from_toc else ""))
    log(f"Writing CBZs to: {args.dest}")
    log(f"Dest disk: {human_mb(usage.free)} free ({free_pct(args.dest):.1f}%), "
        f"{human_mb(usable)} usable above the {args.min_free_pct}% floor; "
        f"estimated need {human_mb(est)} (~{human_mb(avg)}/chapter). "
        f"Local work volume: {free_pct(work_root):.1f}% free.")
    if est > usable:
        fit = int(usable / avg) if avg else 0
        log(f"!! Not enough space for the whole range — expect to stop after "
            f"~{fit} chapters. Free space and re-run to resume.")
    if args.dry_run:
        log("(dry run — nothing downloaded)")
        return 0
    if not worklist:
        log("Nothing to download.")
        return 0

    clean_stale_artifacts(args.dest, work_root)
    state = StateFile(os.path.join(storage.root, "backfill_state.json"))
    state.update(missing_from_toc=missing_from_toc, skipped_specials=specials,
                 dest=args.dest, range={"start": start, "end": args.end},
                 total=len(worklist))

    def on_sigint(signum, frame):
        if breaker.stop.is_set():
            os._exit(130)
        log("\n^C — finishing nothing new, aborting in-flight chapters "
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
                f"{human_mb(result.size):>8}  free {free_pct(args.dest):.1f}%")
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
                fut = executor.submit(download_chapter, ch, toc[ch],
                                      dest_cbz(ch), session, work_root, dl,
                                      limiter, breaker, args.min_free_pct)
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
