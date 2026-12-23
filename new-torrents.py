#!/usr/bin/env python3
# Check for updates to torrents for our mirror
# https://mirror.tsue.net/
#
# This script runs once an hour via cron and raises alerts via healthchecks.io
# We send the output as a POST to /fail in the event of a non-zero exit.

import argparse
import ast
import errno
import faulthandler
import fcntl
import gzip
import html
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
import zlib
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import NamedTuple

# Where transmission stores downloaded torrents
ISO_DIR = Path('/var/lib/transmission/Downloads')

# Query the local daemon independently of HTML publication. One bounded call
# supplies every checker in a run. TrackerChecker makes more of its own, but
# only about torrents that their tracker has refused.
TRANSMISSION_REMOTE = '/usr/local/bin/transmission-remote'
TRANSMISSION_TIMEOUT = 30

# Number of consecutive fetch failures before a domain is reported as down.
# Transient outages are silently ignored until this threshold is reached.
FAIL_THRESHOLD = 3

# Torrents TrackerChecker skips because their tracker's refusal is already
# reported upstream, and only upstream can fix it. Left in, one known problem
# fails every run, and a check that is already failing can't signal a new
# alert. Use exact torrent names; the distro checkers still cover them.
# Once a ticket is fixed, delete its entries. Nothing else refers to them,
# and an empty list is fine. A torrent that is still refused then alerts
# again after FAIL_THRESHOLD runs.
TRACKER_EXCLUSIONS: frozenset[str] = frozenset({
    # Fedora 45 x86_64 Labs, reported 2026-12-14:
    # https://forge.fedoraproject.org/releng/tickets/issues/13645
    'Fedora-Astronomy_KDE-Live-x86_64-45',
    'Fedora-Design_suite-Live-x86_64-45',
    'Fedora-Games-Live-x86_64-45',
    'Fedora-Jam_KDE-Live-x86_64-45',
    'Fedora-Python-Classroom-Live-x86_64-45',
    'Fedora-Scientific_KDE-Live-x86_64-45',
    'Fedora-Security-Live-x86_64-45',
})

# XDG-compliant config dir; created on first run if absent
FAIL_FILE = Path.home() / '.config' / 'new-torrents' / 'failures.json'

# Seconds after which a run is stopped, whatever it is doing. Every request
# has a limit of its own, and by those the slowest checker (Mint, with about
# ten requests in a row) is done within ten minutes. But they don't cover a
# server that sends its response headers a few bytes at a time, or a page
# built to keep one of the parsing patterns busy for hours. A run stuck like
# that would hold LOCK_FILE, so that no other could run until someone killed
# it. The next one is due an hour after this one.
RUN_LIMIT = 30 * 60

# Prevents two overlapping invocations (e.g. a manual run colliding with
# cron, or a prior run stuck far longer than expected) from racing on
# FAIL_FILE and doubling up on every upstream fetch. Uses flock() rather
# than a PID file: the lock lives in the kernel, tied to this process's
# open file descriptor, so it can never go stale across a crash, kill -9,
# or reboot -- there's no on-disk "locked" state to clean up.
LOCK_FILE = Path.home() / '.config' / 'new-torrents' / 'lock'

# Last-known-good parsed Ubuntu support schedule (per-line support-end
# dates, not a precomputed EOL verdict -- the verdict is re-derived from
# the dates as the clock advances, so a cached schedule stays correct
# after a line's tier ends). UbuntuChecker falls back to it when the
# schedule page is unfetchable or unparseable: Canonical keeps past-EOL
# releases on the tracker, so without the fallback every transient
# outage re-alerts each of them as NEW. Failed schedule fetches use the
# cache silently for 72 hours; after that they report a stale-cache alert.
UBUNTU_EOL_CACHE_FILE = Path.home() / '.config' / 'new-torrents' / 'ubuntu-eol.json'

# Membership in the last complete Mint support table, plus the archive
# versions known at that instant. Cached absence says nothing about a
# release that appeared later, so it must never make that new release EOL.
MINT_SUPPORT_CACHE_FILE = Path.home() / '.config' / 'new-torrents' / 'mint-supported.json'

# --update replaces only this script with the version on GitHub's main branch.
# Asked for the branch, raw.githubusercontent.com can still serve the previous
# version for five minutes after a push, which would make an outdated script
# look up to date, or replace a newer one. So ask the API which commit main is
# at, and download that commit's copy.
UPDATE_COMMIT_URL = 'https://api.github.com/repos/jimbair/mirror/commits/main'
UPDATE_URL = 'https://raw.githubusercontent.com/jimbair/mirror/{commit}/new-torrents.py'
MAX_UPDATE_BYTES = 2 * 1024 * 1024


###########
# HELPERS #
###########

class FetchLimitError(ValueError):
    """A response exceeded the encoded or decompressed body size limit."""


class StaleResponseError(ValueError):
    """An upstream cache answered from an expired entry, for a source
    whose checker treats an old copy as an outage (see
    Checker._STALE_IS_FAILURE_NAMES)."""


class TorrentState(NamedTuple):
    """What Transmission's list says about a torrent's errors: the code
    (see _TORRENT_ERROR_CODES), Transmission's message, which for a
    tracker error is the tracker's own answer exactly as received, and
    the ID that transmission-remote --torrent takes. The daemon renumbers
    its torrents when it restarts, so an ID is only good within one run."""
    name: str
    code: int
    message: str
    id: int


class Announce(NamedTuple):
    """How a torrent's latest finished announce to one tracker went. The
    time comes first, so that the latest of several is their max()."""
    when: int
    # Transmission's or the tracker's own words; "Success" if it worked.
    result: str
    succeeded: bool
    timed_out: bool


class TransmissionInventory(NamedTuple):
    """One validated snapshot of the daemon's torrent list, shared
    read-only by every checker thread."""
    # Exact names of every torrent, whatever its status.
    names: frozenset[str]
    # Every torrent's error state, sorted. None when any row's error
    # fields or ID were missing or invalid: the names stay usable, but an
    # unreadable error must never pass for "no error" (TrackerChecker
    # would retire every refusal it is counting).
    states: tuple[TorrentState, ...] | None


# Transmission's tr_stat_errtype (libtransmission/transmission.h):
# 0 no error, 1 tracker warning, 2 tracker error, 3 local error.
_TORRENT_ERROR_CODES = frozenset({0, 1, 2, 3})


def _printable(text: str) -> str:
    """Backslash-escape every non-printable character (line breaks, tabs,
    ESC and the like). Alerts are one per line, and some of their text
    comes from upstream pages and remote trackers that could otherwise
    split a line or send escape sequences to the terminal. Bytes that
    surrogateescape kept are escaped too, because print() can't encode
    them. Spaces and printable Unicode stay as they are, so a torrent
    name remains recognizable, and escaping twice changes nothing."""
    return ''.join(ch if ch.isprintable() else ch.encode('unicode_escape').decode('ascii')
                   for ch in text)


def _rpc_torrents(output: str) -> list:
    """Return the torrents list from a transmission-remote --json reply,
    or raise ValueError if the request didn't succeed. The rows
    themselves are not validated."""
    reply = json.loads(output)
    if not isinstance(reply, dict):
        raise ValueError('expected a Transmission RPC response object')

    # transmission-remote --json prints the raw response before its normal
    # RPC error checks, so even exit 0 can contain an error. Its 4.1 client
    # also negotiates between the legacy envelope and JSON-RPC 2.0; validate
    # the corresponding success result before accepting either reply.
    if 'error' in reply:
        error = reply['error']
        message = (error.get('message', 'unknown error') if isinstance(error, dict)
                   else 'invalid error response')
        raise ValueError(f'Transmission RPC error: {message}')
    if 'jsonrpc' in reply:
        if reply['jsonrpc'] != '2.0':
            raise ValueError('unsupported Transmission JSON-RPC version')
        arguments = reply.get('result')
    else:
        if reply.get('result') != 'success':
            raise ValueError(f'Transmission RPC failed: {reply.get("result", "missing result")}')
        arguments = reply.get('arguments')

    if not isinstance(arguments, dict) or not isinstance(arguments.get('torrents'), list):
        raise ValueError('Transmission RPC response has no valid torrents list')
    return arguments['torrents']


def _parse_transmission_inventory(output: str) -> TransmissionInventory:
    """Validate a complete RPC inventory: exact torrent names, plus the
    error state --list returns for each torrent."""
    names = set()
    states = []
    states_readable = True
    for torrent in _rpc_torrents(output):
        if (not isinstance(torrent, dict)
                or not isinstance(torrent.get('name'), str) or not torrent['name']):
            # A bad sibling cannot be treated as an absent torrent: that
            # would manufacture NEW/ORPHAN alerts from an incomplete list.
            raise ValueError('Transmission RPC inventory contains an invalid torrent name')
        names.add(torrent['name'])
        # --list requests error and its message for every torrent. The
        # JSON-RPC 2.0 envelope spells the message error_string and the
        # legacy envelope errorString (libtransmission/api-compat.cc).
        # Error fields only feed TrackerChecker, so a bad one does not
        # invalidate the names the distro checkers compare against; it
        # makes the error state unknown instead, never "no error". So does
        # an unusable ID: without it, TrackerChecker can't look up how a
        # torrent's announces went or have it announced again.
        code = torrent.get('error')
        message = torrent.get('error_string', torrent.get('errorString'))
        torrent_id = torrent.get('id')
        if (not isinstance(code, int) or isinstance(code, bool)
                or code not in _TORRENT_ERROR_CODES or not isinstance(message, str)
                or not isinstance(torrent_id, int) or isinstance(torrent_id, bool)
                or torrent_id < 1):
            states_readable = False
        else:
            states.append(TorrentState(torrent['name'], code, message, torrent_id))
    # An empty list is a valid inventory. Preserve spaces, Unicode and HTML
    # characters in names, and share one immutable snapshot across threads.
    return TransmissionInventory(
        frozenset(names), tuple(sorted(states)) if states_readable else None)


# Everything a failed transmission-remote call or an unusable reply raises.
_TRANSMISSION_ERRORS = (OSError, subprocess.SubprocessError, UnicodeError, ValueError)


def _transmission_remote(*args: str, errors: str = 'strict') -> str:
    """Run one bounded command against the local daemon and return its
    output, with errors saying what to do about invalid UTF-8 (as for
    bytes.decode). Failures raise one of _TRANSMISSION_ERRORS."""
    result = subprocess.run(
        [TRANSMISSION_REMOTE, *args],
        capture_output=True, text=True, encoding='utf-8', errors=errors,
        timeout=TRANSMISSION_TIMEOUT,
    )
    if result.returncode != 0:
        detail = ' '.join(result.stderr.split())[:200] or 'no stderr output'
        raise ValueError(f'transmission-remote exit {result.returncode}: {detail}')
    return result.stdout


def _transmission_alert(error: Exception) -> str:
    """The alert for a failed Transmission call. Keeps the
    one-alert-per-line contract even if the CLI/RPC diagnosis contains
    line breaks, and bounds diagnostic output from a bad reply. _run()
    prints it directly, so unlike a checker's it is escaped here."""
    return f"ERROR:transmission: {_printable(' '.join(str(error).split()))[:300]}"


def _load_transmission_inventory() -> TransmissionInventory:
    """Take one live inventory snapshot without writing any shared files."""
    # The reply includes what trackers answered, which Transmission copies
    # into its JSON unchecked (libtransmission/variant-json.cc, 4.1.5). If
    # that had to be valid UTF-8, one Latin-1 character in a refusal would
    # stop every checker for as long as the torrent showed it. Keep such
    # bytes as surrogates: "replace" could make two different names equal.
    return _parse_transmission_inventory(
        _transmission_remote('--json', '--list', errors='surrogateescape'))


class FailureTracker:
    """Persists consecutive fetch failure counts across runs.

    Counts are loaded from JSON at construction, held in memory while checkers
    run, then written back once via save() only if they changed. This avoids
    concurrent read/write races from the threaded checkers and skips unnecessary
    disk writes on clean runs. Surviving reboots prevents a reboot from silently
    resetting an ongoing outage counter.

    Thread-safety: every counter name belongs to exactly one checker
    thread (Mint owns Linux-Mint/-VERSION/-Supported, Ubuntu owns
    Ubuntu/Ubuntu-EOL, TrackerChecker owns every "Tracker:" and
    "Silent-tracker:" name, the rest own their distro name), so no two
    threads ever update the same counter, and save() runs once on the
    main thread after the executor drains. The lock exists for names():
    TrackerChecker lists its own counters to retire the ones for
    recovered or removed torrents, and iterating the shared dict while
    another thread adds or deletes its key raises RuntimeError. It makes
    each call atomic, not a sequence of calls: a counter shared between
    threads would still need its increment and threshold check done as
    one locked step.
    """

    def __init__(self, path: Path, threshold: int) -> None:
        self._path      = path              # noqa: E221
        self._threshold = threshold         # noqa: E221
        self._lock      = threading.Lock()  # noqa: E221
        self._counts    = self._load()      # noqa: E221
        self._dirty     = False             # noqa: E221

    def increment(self, name: str) -> None:
        """Increment the failure counter for name."""
        with self._lock:
            self._counts[name] = self._counts.get(name, 0) + 1
            self._dirty = True

    def clear(self, name: str) -> None:
        """Remove the failure counter for name if one exists."""
        with self._lock:
            if name in self._counts:
                del self._counts[name]
                self._dirty = True

    def at_threshold(self, name: str) -> bool:
        """Return True if name has reached the alert threshold."""
        with self._lock:
            return self._counts.get(name, 0) >= self._threshold

    def count(self, name: str) -> int:
        """Return the current consecutive-failure count for name."""
        with self._lock:
            return self._counts.get(name, 0)

    def names(self, prefix: str) -> list[str]:
        """Return a snapshot of the counter names that start with prefix,
        safe to iterate while counters are added or cleared."""
        with self._lock:
            return [name for name in self._counts if name.startswith(prefix)]

    def save(self) -> None:
        """Write counts to disk if they changed. Called once after all
        checkers finish, via a same-directory temp file + os.replace()
        (atomic rename on POSIX): a crash mid-write would otherwise leave
        a truncated JSON file that _load() silently discards, wiping the
        very outage counters this file exists to preserve.
        """
        with self._lock:
            if not self._dirty:
                return
            payload = json.dumps(self._counts, indent=2)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + '.tmp')
        tmp.write_text(payload)
        os.replace(tmp, self._path)

    # Internal

    def _load(self) -> dict[str, int]:
        try:
            data = json.loads(self._path.read_text())
        except (json.JSONDecodeError, UnicodeError, OSError):
            return {}
        # Valid JSON that isn't an object (e.g. a list) would raise at
        # the per-checker counter accesses; treat it like a corrupt file.
        # Values must be ints too: a hand-edited entry like
        # {"Debian": "2"} would otherwise raise TypeError inside fetch()'s
        # except-handler (str + int / str >= int), surfacing as a
        # recurring EXCEPTION alert on every failed fetch until the file
        # is repaired manually. Anything save() didn't write starts
        # fresh; bools are excluded despite being an int subclass,
        # since True/False aren't meaningful failure counts.
        if not isinstance(data, dict):
            return {}
        return {
            name: count
            for name, count in data.items()
            if isinstance(count, int) and not isinstance(count, bool)
        }


def ver_key(v: str) -> tuple[int, ...]:
    """Version sort key: splits on any non-numeric delimiter."""
    return tuple(int(x) for x in re.findall(r'\d+', v))


##################
# STATUS DISPLAY #
##################

class StatusDisplay:
    """Live per-checker status display for --verbose mode.

    Maintains one status line per checker, redrawn in place using ANSI cursor
    control. Each line shows elapsed time and the checker's current activity.
    A background thread refreshes the display every second so long-running
    checkers (e.g. Debian rsync) show elapsed time ticking even when silent.

    Output is left in place on close() so the final state is visible after
    the run completes. Alerts print below the display block.

    Thread-safe: all mutations go through a single lock.

    Color coding:
      dim    - waiting to start
      yellow - running
      green  - finished, no alerts
      cyan   - finished with alerts
      red    - finished via an unhandled exception in check()
    """

    _ERASE_LINE = '\x1b[2K'   # noqa: E221
    _CURSOR_UP  = '\x1b[{}A'  # noqa: E221
    _RESET      = '\x1b[0m'   # noqa: E221
    _DIM        = '\x1b[2m'   # noqa: E221
    _YELLOW     = '\x1b[33m'  # noqa: E221
    _GREEN      = '\x1b[32m'  # noqa: E221
    _CYAN       = '\x1b[36m'  # noqa: E221
    _RED        = '\x1b[31m'  # noqa: E221

    def __init__(self, names: list[str]) -> None:
        self._names                    = names                          # noqa: E221
        self._lock                     = threading.Lock()               # noqa: E221
        self._status: dict[str, str]   = {n: 'waiting' for n in names}  # noqa: E221
        self._start: dict[str, float]  = {}                             # noqa: E221
        self._alerts: dict[str, int]   = {}                             # noqa: E221
        self._done: dict[str, bool]    = {n: False for n in names}      # noqa: E221
        self._errored: dict[str, bool] = {}                             # noqa: E221

        # Measure terminal width once; used to compute physical row count when
        # a rendered line wraps. Falls back to 80 if stderr is not a tty.
        try:
            self._term_width = os.get_terminal_size(sys.stderr.fileno()).columns
        except OSError:
            self._term_width = 80

        # Reserve space by printing the initial waiting lines, and remember
        # how many physical rows each occupied. _redraw() needs this on the
        # NEXT call to know how far to move the cursor up — using the row
        # counts of the content it's about to print instead would drift
        # whenever a line's wrapped height changes between redraws (e.g. a
        # long "fetch failed: <url error>" message, then a short one next
        # tick), corrupting the live display.
        initial_lines = [self._render_line(name) for name in names]
        for line in initial_lines:
            self.write(line)
        self._last_rows = [self._physical_rows(line) for line in initial_lines]

        # Background thread redraws every second so elapsed timers tick
        # for silent checkers (e.g. Debian rsync)
        self._stop_refresh = threading.Event()
        self._refresh_thread = threading.Thread(target=self._refresh_loop, daemon=True)
        self._refresh_thread.start()

    @staticmethod
    def write(text: str = '', end: str = '\n') -> None:
        """Write to stderr, or give up on it once that fails, as it does
        after `--verbose 2>&1 | head` has seen enough. The display is only
        a convenience, and an error raised here would end the run without
        printing its alerts or saving the failure counts. Replacing the
        stream, rather than only skipping later writes, also lets Python
        flush it at exit; failing at that changes the exit code to 120."""
        try:
            print(text, file=sys.stderr, end=end)
        except OSError:
            # The display isn't plain ASCII, and the locale might be.
            sys.stderr = open(os.devnull, 'w', encoding='utf-8')

    # Public interface called by Checker

    def update(self, name: str, msg: str) -> None:
        with self._lock:
            self._status[name] = msg
            self._redraw()

    def start(self, name: str) -> None:
        with self._lock:
            self._start[name] = time.monotonic()
            self._status[name] = 'running'
            self._redraw()

    def finish(self, name: str, alert_count: int) -> None:
        with self._lock:
            self._done[name] = True
            self._alerts[name] = alert_count
            elapsed = time.monotonic() - self._start.get(name, time.monotonic())
            noun = 'alert' if alert_count == 1 else 'alerts'
            self._status[name] = f'done in {elapsed:.1f}s — {alert_count} {noun}'
            self._redraw()

    def error(self, name: str) -> None:
        """Mark a checker as having raised an unhandled exception in check().

        Distinct from finish(): this is for genuine bugs (a checker's own
        parsing logic blowing up), not the anticipated fetch()/rsync failure
        modes, which still route through finish() via a normal alert.
        """
        with self._lock:
            self._done[name] = True
            self._errored[name] = True
            elapsed = time.monotonic() - self._start.get(name, time.monotonic())
            self._status[name] = f'error after {elapsed:.1f}s'
            self._redraw()

    def close(self) -> None:
        """Stop the refresh thread and leave final state visible."""
        self._stop_refresh.set()
        self._refresh_thread.join()
        with self._lock:
            self._redraw()

    # Internal

    def _refresh_loop(self) -> None:
        """Redraw every second so elapsed timers tick for silent checkers."""
        while not self._stop_refresh.wait(timeout=1.0):
            with self._lock:
                self._redraw()

    def _physical_rows(self, rendered: str) -> int:
        """Number of terminal rows a rendered line occupies after wrapping."""
        visible = re.sub(r'\x1b\[[^m]*m', '', rendered)
        if self._term_width <= 0:
            return 1
        # Ceiling division: how many full terminal rows does this line consume?
        return max(1, (len(visible) + self._term_width - 1) // self._term_width)

    def _redraw(self) -> None:
        # Re-measure on every redraw rather than trusting the width from
        # __init__: if the user resizes the terminal mid-run, a stale
        # width here would make _physical_rows() estimate a row count
        # that no longer matches how the real terminal actually wraps the
        # line it's about to print, corrupting the cursor-up math on
        # every subsequent redraw from that point on.
        try:
            self._term_width = os.get_terminal_size(sys.stderr.fileno()).columns
        except OSError:
            self._term_width = 80

        rendered = [self._render_line(name) for name in self._names]

        # Move up to the top of the block as it currently exists on screen
        # (based on what was actually last printed, tracked in _last_rows),
        # erase every row it occupies, then print the new block fresh.
        # Erasing and reprinting line-by-line in place only works if each
        # line's wrapped height is unchanged since the last redraw; grouping
        # it into one whole-block erase avoids relying on that.
        old_total = sum(self._last_rows)
        if old_total:
            self.write(self._CURSOR_UP.format(old_total), end='')
        for _ in range(old_total):
            self.write(self._ERASE_LINE)
        if old_total:
            self.write(self._CURSOR_UP.format(old_total), end='')

        for line in rendered:
            self.write(line)

        self._last_rows = [self._physical_rows(line) for line in rendered]

    def _render_line(self, name: str) -> str:
        status = self._status[name]
        if self._done[name]:
            if self._errored.get(name):
                color = self._RED
            else:
                color = self._CYAN if self._alerts.get(name, 0) else self._GREEN
            timing = ''
        elif name in self._start:
            color  = self._YELLOW                                              # noqa: E221
            secs   = time.monotonic() - self._start[name]                      # noqa: E221
            timing = f' {self._DIM}({secs:.1f}s){self._RESET}'
        else:
            color  = self._DIM                                                 # noqa: E221
            timing = ''
        return f'  {color}{name:<20}{self._RESET} {status}{timing}'


################
# BASE CHECKER #
################

class Checker(ABC):
    """Base class for all distro checkers.

    Each subclass implements check() and calls self.alert(), self.check_iso(),
    self.check_dir(), and self.fetch() rather than touching any module globals.
    After run() returns, self.updates contains all alerts raised.
    """

    _FETCH_TIMEOUT = 10
    _FETCH_BUDGET = 30.0
    _MAX_FETCH_BYTES = 8 * 1024 * 1024
    _MAX_DECODED_BYTES = 16 * 1024 * 1024
    _READ_CHUNK = 64 * 1024
    # A source with its own freshness policy can defer generic DOWN alerts.
    _DEFERRED_FAILURE_NAMES: frozenset[str] = frozenset()
    # Sources whose fetch fails, rather than succeeds, when an upstream
    # cache says it answered from an expired entry. Opt-in per counter
    # name: most checkers can't tell an old copy from a current one and
    # are better served by the page than by an outage.
    _STALE_IS_FAILURE_NAMES: frozenset[str] = frozenset()
    # nginx $upstream_cache_status values meaning the body came from an
    # expired entry: STALE (origin unreachable or erroring, served under
    # proxy_cache_use_stale) and UPDATING (served while another request
    # refreshes the entry). REVALIDATED means the origin confirmed the
    # copy, so it counts as fresh.
    _STALE_CACHE_STATUSES = frozenset({'STALE', 'UPDATING'})

    def __init__(self, iso_dir: Path, known_torrents: frozenset[str],
                 failures: FailureTracker,
                 display: 'StatusDisplay | None' = None, *,
                 torrent_states: tuple[TorrentState, ...] | None = ()) -> None:
        self.iso_dir = iso_dir
        # All checker threads receive the same immutable snapshot, queried
        # before the executor starts. Membership stays O(1) even for Debian's
        # hundreds of checks, without another daemon call per artifact.
        self._known_torrents = known_torrents
        # The same snapshot's error rows (TransmissionInventory.states);
        # only TrackerChecker reads them.
        self._torrent_states = torrent_states
        self.updates: set[str] = set()
        self._page: str = ''
        self._failures = failures
        self._display = display
        self._name = self.__class__.__name__
        self._last_failure_reason: str | None = None

    def _debug(self, msg: str) -> None:
        if self._display:
            self._display.update(self._name, _printable(msg))

    # Public interface called by subclasses

    def alert(self, name: str) -> None:
        # Names scraped from a page, a server's HTTP reason and a tracker's
        # answer all end up here. Escape them once for every checker, so
        # that none can forge a second alert or reach the terminal raw.
        name = _printable(name)
        self._debug(f'alert {name}')
        self.updates.add(name)

    def fetch(self, url: str, name: str) -> bool:
        """Fetch url into self._page. Tracks consecutive failures per name.
        Returns True on success, False on failure.
        """
        domain = url.split('/')[2]
        self._debug(f'fetch {url}')
        deadline = time.monotonic() + self._FETCH_BUDGET
        try:
            req = urllib.request.Request(
                url,
                # Mimic curl's UA; some servers (e.g. Proxmox) return stripped
                # pages to non-browser agents
                headers={'Accept-Encoding': 'gzip, deflate', 'User-Agent': 'curl/8.5.0'},
            )
            with urllib.request.urlopen(req, timeout=self._FETCH_TIMEOUT) as resp:
                if name in self._STALE_IS_FAILURE_NAMES:
                    stale = self._stale_cache_status(resp.headers)
                    if stale is not None:
                        # Fail here, before the body is read, so the
                        # outage is counted like any other: a stale copy
                        # must not clear a running failure streak or
                        # show "fetch ok" under --verbose.
                        raise StaleResponseError(
                            f'served from an expired cache entry '
                            f'(X-Cache-Status: {stale})')
                raw = self._read_body(resp, deadline)
                encoding = resp.headers.get_content_charset('utf-8')
                ce = resp.headers.get('Content-Encoding', '').strip().lower()
                if ce == 'gzip':
                    # GzipFile.read(size) limits decompression itself, not
                    # just the length checked after allocating the output.
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as decoded:
                        raw = decoded.read(self._MAX_DECODED_BYTES + 1)
                elif ce == 'deflate':
                    # RFC 1950 (zlib-wrapped) is the correct interpretation
                    # of "deflate", but some servers actually send raw,
                    # headerless RFC 1951 deflate despite the label.
                    # zlib.decompress()'s default wbits expects the zlib
                    # wrapper and raises on raw deflate; retry with
                    # negative wbits (raw deflate, no header/trailer) if
                    # the first attempt fails, rather than treating a
                    # merely-mislabeled body as a fetch failure.
                    try:
                        raw = self._inflate(raw, zlib.MAX_WBITS)
                    except zlib.error:
                        raw = self._inflate(raw, -zlib.MAX_WBITS)
                if len(raw) > self._MAX_DECODED_BYTES:
                    raise FetchLimitError('decoded response exceeds '
                                          f'{self._MAX_DECODED_BYTES} bytes')
                self._page = raw.decode(encoding, errors='replace')
                self._check_deadline(deadline)

            self._debug(f'fetch ok ({len(self._page)} bytes)')
            self._failures.clear(name)
            return True

        # URLError/OSError cover connection- and DNS-level failures. The rest
        # are malformed-response failure modes that are just as much "this
        # fetch didn't work" but aren't OSError subclasses, so without them
        # a single bad response anywhere crashes the whole threaded run and
        # silently drops every other checker's results: zlib.error or
        # EOFError from a corrupt or truncated "Content-Encoding:
        # gzip/deflate" body, LookupError from a garbage charset name in the
        # Content-Type header, and http.client.HTTPException (e.g.
        # IncompleteRead) from a connection that drops mid-response.
        # ValueError covers a charset that exists but can't be used
        # ("undefined", from a JavaScript server's unset variable, raises
        # UnicodeError) and a redirect to an unusable address, as well as
        # FetchLimitError and StaleResponseError. The latter is raised above
        # only for opted-in sources.
        except (urllib.error.URLError, OSError, zlib.error, EOFError, ValueError,
                LookupError, http.client.HTTPException) as e:
            self._page = ''
            self._record_failure(name, domain, self._describe_fetch_error(e))
            return False

    @classmethod
    def _stale_cache_status(cls, headers) -> str | None:
        """The X-Cache-Status entry marking an expired-cache answer, or None.

        Canonical's content cache writes "$upstream_cache_status from
        <host>" (e.g. "STALE from content-cache-il3/1"), so only the
        first word is a status; matching "stale" anywhere would also
        discard a fresh page from a host whose name happens to contain
        it. Layered caches can each add the header, as separate lines or
        folded into one comma-separated value, and an inner cache's
        STALE survives behind an outer HIT -- so check every entry, not
        just the first header returned by headers.get().
        """
        for value in headers.get_all('X-Cache-Status') or ():
            for entry in str(value).split(','):
                words = entry.split()
                if words and words[0].upper() in cls._STALE_CACHE_STATUSES:
                    return ' '.join(words)
        return None

    def _check_deadline(self, deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError(f'HTTP fetch exceeded {self._FETCH_BUDGET:g}s elapsed limit')

    def _read_body(self, response, deadline: float) -> bytes:
        """Read within a size/elapsed budget, keeping the socket timeout.

        HTTPResponse.read() can keep filling its buffer forever if a
        server trickles data often enough to reset the socket timeout.
        read1() performs at most one underlying read, so every received
        chunk returns control to the deadline check. An individual blocked
        operation can still take up to _FETCH_TIMEOUT seconds; this is not
        a process-level watchdog for OS name resolution, connection setup or
        response headers that arrive bit by bit. RUN_LIMIT is.
        """
        chunks: list[bytes] = []
        size = 0
        while True:
            self._check_deadline(deadline)
            chunk = response.read1(min(self._READ_CHUNK,
                                       self._MAX_FETCH_BYTES - size + 1))
            self._check_deadline(deadline)
            if not chunk:
                # read1() does not raise on premature EOF for a response
                # with Content-Length, unlike read(). HTTPResponse keeps
                # the outstanding byte count in length; chunked and
                # close-delimited bodies leave it None. A partial listing
                # must not clear outage counters or justify cleanup alerts.
                remaining = getattr(response, 'length', None)
                if isinstance(remaining, int) and remaining > 0:
                    raise http.client.IncompleteRead(b''.join(chunks), remaining)
                return b''.join(chunks)
            size += len(chunk)
            if size > self._MAX_FETCH_BYTES:
                raise FetchLimitError(f'encoded response exceeds {self._MAX_FETCH_BYTES} bytes')
            chunks.append(chunk)

    def _inflate(self, raw: bytes, wbits: int) -> bytes:
        decoder = zlib.decompressobj(wbits)
        decoded = decoder.decompress(raw, self._MAX_DECODED_BYTES + 1)
        if len(decoded) > self._MAX_DECODED_BYTES or decoder.unconsumed_tail:
            raise FetchLimitError(f'decoded response exceeds {self._MAX_DECODED_BYTES} bytes')
        if not decoder.eof:
            raise zlib.error('incomplete deflate stream')
        return decoded

    @staticmethod
    def _describe_fetch_error(e: Exception) -> str:
        """One-line reason for a failed fetch: the exception type plus its
        message ('socket.gaierror: [Errno -2] Name or service not known',
        'TimeoutError: timed out'), or 'HTTP 503 Service Unavailable' for an
        HTTP error status. URLError wraps the real cause in .reason, so
        unwrap it rather than reporting a bare 'URLError'."""
        if isinstance(e, urllib.error.HTTPError):
            return f'HTTP {e.code} {e.reason}'
        if isinstance(e, urllib.error.URLError) and isinstance(e.reason, Exception):
            e = e.reason
        detail = ' '.join(str(e).split())
        return f'{type(e).__name__}: {detail}' if detail else type(e).__name__

    def _record_failure(self, name: str, domain: str, reason: str) -> None:
        """Count one failed fetch for name. Once the threshold is reached,
        raise DOWN:<domain> together with the reason and the consecutive-
        failure count. The alert used to be the bare domain, which threw
        away the one thing worth knowing when it fires: whether the
        upstream timed out, refused the connection, failed DNS, or
        answered 503. The reason is free text (like EXCEPTION:) rather
        than a per-cause prefix, so rsync's many exit codes and any fetch
        exception are covered without a catch-all bucket. Shared by
        fetch() and the rsync path so both report the same way.
        """
        self._failures.increment(name)
        self._last_failure_reason = reason
        self._debug(f'failed: {reason}')
        # Ubuntu EOL alerts depend on cache freshness, not fetch count.
        # Still count attempts so a later alert retains diagnostics.
        if name in self._DEFERRED_FAILURE_NAMES:
            return
        # Check threshold against in-memory state; no disk read needed
        if self._failures.at_threshold(name):
            n = self._failures.count(name)
            self.alert(f'DOWN:{domain}: {reason} ({n} consecutive failures)')

    def body_ok(self, alert_name: str, min_len: int = 250) -> bool:
        """Return False and alert if self._page is empty or below min_len
        characters. self._page is already decoded to str by this point, so
        this counts characters, not raw bytes -- for non-ASCII content the
        two diverge, making this marginally stricter than a byte count
        would be, but the purpose is just to catch empty/error responses,
        so that's harmless. A short response usually means a transient
        error page or a CDN block rather than real content; 250 is safely
        below any valid index page.
        """
        if not self._page or len(self._page) < min_len:
            self.alert(alert_name)
            return False
        return True

    def _known_to_transmission(self, name: str) -> bool:
        """True if name exactly matches a registered torrent's full name.

        A plain substring test would treat e.g. 'Fedora-Workstation-Live-x86_64-42'
        as already known if only '...-420' were actually present --
        silently hiding a genuinely missing release. Whole-name membership
        also preserves names containing spaces, and cannot mistake a word
        within an unrelated torrent's name for a registered artifact.
        """
        return name in self._known_torrents

    def _safe_path(self, name: str) -> Path | None:
        """The path of name in iso_dir, or None if name itself would
        escape iso_dir entirely. name is never opened or read -- only
        checked for existence/size/is_dir -- but a compromised or simply
        misbehaving upstream page could still use a crafted name to probe
        for the existence of arbitrary files on the host: a relative
        '../../etc/passwd'-style name climbs out via '..' segments, and
        an absolute name like '/etc/passwd' exploits Path's own '/'
        operator semantics, where an absolute right-hand side replaces
        the left side entirely rather than being appended to it. Neither
        is a currently expected shape for any of these checkers' scraped
        names, so treat either as suspicious rather than silently
        resolving somewhere unintended.

        Only the name is judged, so don't resolve() the path. A symlink in
        iso_dir is the maintainer's own, such as one to an ISO moved to
        another disk. Following it blamed upstream (UNSAFE) for a local
        link, and one that points to itself raised RuntimeError on Python
        3.11 and 3.12. _has_content() and is_dir() cope with both.
        """
        path = Path(name)
        if path.is_absolute() or '..' in path.parts:
            return None
        return self.iso_dir / path

    def check_iso(self, iso: str, new_alert: str = '') -> None:
        """Check a flat ISO file against transmission status and local disk."""
        if not new_alert:
            new_alert = f'NEW:{iso}'
        # Transmission knows about this ISO; nothing to do
        if self._known_to_transmission(iso):
            return
        path = self._safe_path(iso)
        if path is None:
            self.alert(f'UNSAFE:{iso}')
            return
        # ISO is on disk but transmission has no record of it
        if self._has_content(path):
            self.alert(f'ORPHAN:{iso}')
        # ISO is not on disk and not known to transmission
        else:
            self.alert(new_alert)

    @staticmethod
    def _has_content(path: Path) -> bool:
        # A single stat avoids a redundant lookup and the exists()/stat()
        # race when Transmission or the maintainer removes a file between
        # calls. Keep real I/O/permission errors visible to run() rather
        # than misreporting them as a newly missing release.
        try:
            return path.stat().st_size > 0
        except OSError as e:
            if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                return False
            raise

    def check_dir(self, directory: str) -> None:
        """Check a torrent directory against transmission status and local disk."""
        # Transmission knows about this directory; nothing to do
        if self._known_to_transmission(directory):
            return
        path = self._safe_path(directory)
        if path is None:
            self.alert(f'UNSAFE:{directory}')
            return
        # Directory is on disk but transmission has no record of it
        if path.is_dir():
            self.alert(f'ORPHAN:{directory}')
        # Directory is not on disk and not known to transmission
        else:
            self.alert(f'NEW:{directory}')

    def run(self) -> set[str]:
        """Run the check and return accumulated alerts.

        An unexpected exception inside check() — a bug in a checker's own
        parsing logic, distinct from the anticipated fetch()/rsync failure
        modes that already alert and return normally — is caught here
        rather than left to propagate. Uncaught, it would surface via
        future.result() in main(), aborting the whole threaded run: every
        other checker's results get dropped, failures.save() never runs,
        and display.close() never runs, leaving a half-drawn status board.
        Converting it into an alert keeps this checker's failure isolated
        and visible in the normal report instead of a bare traceback.
        """
        if self._display:
            self._display.start(self._name)
        try:
            self.check()
        except Exception as e:
            # The alert is the only record of the crash, and str(e) alone
            # can be as little as a key or nothing at all.
            self.alert(f'EXCEPTION:{self._name}: {self._describe_fetch_error(e)}')
            if self._display:
                self._display.error(self._name)
            return self.updates
        if self._display:
            self._display.finish(self._name, len(self.updates))
        return self.updates

    @abstractmethod
    def check(self) -> None:
        """Perform all checks for this distro. Implemented by each subclass."""


####################
# DISTRO SUBCLASSES #
####################

class MintChecker(Checker):
    """Linux Mint — every supported release from download_all.php; local copies of past-EOL versions flagged EOL.

    pub.linuxmint.io/stable/ is a never-pruned archive (every release
    from 19.3 on is still listed), so it says nothing about which versions
    are supported; download_all.php is the one-stop anchor, listing only
    currently supported releases. Each supported version is therefore
    tracked independently, the same shape as Ubuntu's per-line tracking:
    a listed version with no local ISOs yet alerts NEW:Linux-Mint-VER,
    and once any local file exists for it, per-file checks run against
    its own directory listing (fetched lazily, only when needed). Local
    ISOs of a version the support page doesn't list are past EOL and are
    surfaced as EOL:Linux-Mint-VER, repeating every run until the local
    files are removed. When the support page is unfetchable or
    unparseable, the last complete support table is used instead; only
    when no cache exists does the checker fail open and track just the
    newest version without classifying anything as past EOL.

    Version-level alerts:
      NEW:Linux-Mint-VER   - a tracked version has no matching ISOs on disk yet
      EOL:Linux-Mint-VER   - local ISOs exist for a version not listed on
                             download_all.php; repeats every run until the
                             local files are removed

    Per-file alerts (only once at least one local ISO matches that version):
      NEW:ISO    - version ISO absent from disk and unknown to transmission
      ORPHAN:ISO - version ISO present on disk but unknown to transmission
      STALE:ISO  - local ISO dropped from its version's listing, or
                   unparseable

      MISSING:linuxmint-*.iso  - no Linux Mint ISOs found on our disk at all
      MALFORMED:Linux-Mint     - stable index returned no version directories
      MALFORMED:Linux-Mint-VER - version directory returned no ISOs
      MALFORMED:Linux-Mint-Supported - support page returned no version cells
    """

    # pub.linuxmint.io ships the very first release of a major with a bare,
    # dot-less filename too (e.g. linuxmint-22-cinnamon-64bit.iso, confirmed
    # against a live mirror) -- point releases within that major then use a
    # dotted version (linuxmint-22.1-cinnamon-64bit.iso). Anchored right
    # after "linuxmint-" rather than searched anywhere in the string, so it
    # can't mistake a stray digit run elsewhere in the filename (e.g.
    # "64bit") for the version if the real version segment were ever
    # missing -- the plain [0-9]+\.[0-9]+ search here originally couldn't
    # see the bare-major case at all, which meant a fully-mirrored new
    # major release would loop forever reporting NEW:Linux-Mint-VER since
    # local_current could never match it.
    _VERSION_RE = re.compile(r'^linuxmint-(\d+(?:\.\d+)*)-')

    # download_all.php lists only currently supported releases; each
    # version sits in its own table cell, e.g. <td rowspan="3">22.3</td>
    # (a brand-new major uses the bare form, e.g. "21", matching the pub
    # index and the filenames). The page also carries an LMDE row
    # (version "7"), which is not a linuxmint release -- its artifacts
    # are lmde-*.iso under a different archive path. The package-base
    # column distinguishes Debian-based LMDE from Ubuntu-based Mint.
    _supported_cache_path: Path = MINT_SUPPORT_CACHE_FILE

    def _parse_supported(self) -> set[str] | None:
        """Accept a complete releases table, not an isolated numeric cell.

        An LMDE-only response or a truncated table must not turn an empty
        supported set into evidence that every older Mint release is EOL.
        Header and row validation also catch one row drifting while other
        rows still happen to match; whitespace/attribute ordering is noise.

        All releases have always been in one table. If there are two, such
        as one per major release, the first alone would make the releases
        in the other EOL and replace the good cache. Which of them are
        supported is for a person to see, so that is malformed as well.
        """
        found: set[str] = set()
        for table in re.findall(r'<table\b[^>]*>(.*?)</table>', self._page,
                                re.DOTALL | re.IGNORECASE):
            rows = re.findall(r'<tr\b[^>]*>(.*?)</tr>', table,
                              re.DOTALL | re.IGNORECASE)
            if not rows:
                continue
            headers = [' '.join(re.sub(r'<[^>]+>', ' ', c).split()).lower()
                       for c in re.findall(r'<th\b[^>]*>(.*?)</th>', rows[0],
                                           re.DOTALL | re.IGNORECASE)]
            if headers != ['version', 'codename', 'edition', 'package base', 'status']:
                continue
            if found or len(re.findall(r'<tr\b', table, re.IGNORECASE)) != len(rows):
                return None
            for row in rows[1:]:
                cells = re.findall(r'<td\b([^>]*)>(.*?)</td>', row,
                                   re.DOTALL | re.IGNORECASE)
                if not cells:
                    return None
                attrs, first = cells[0]
                text = re.sub(r'<[^>]+>', '', first).strip()
                if re.search(r'\browspan\s*=', attrs, re.IGNORECASE):
                    if not re.fullmatch(r'\d+(?:\.\d+)*', text) or len(cells) != 5:
                        return None
                    base = ' '.join(html.unescape(re.sub(
                        r'<[^>]+>', ' ', cells[3][1])).split()).lower()
                    if re.match(r'ubuntu(?:\s|$)', base):
                        found.add(text)
                    elif not re.match(r'debian(?:\s|$)', base):
                        return None
                elif re.fullmatch(r'\d+(?:\.\d+)*', text):
                    return None
            if not found:
                return None
        # Publication and cache timing can leave the archive listing
        # behind this page. Never discard explicit support evidence
        # merely because that independent listing lacks a version.
        return found or None

    def _support_cache_save(self, supported: set[str], archive: set[str]) -> None:
        payload = {'supported': sorted(supported, key=ver_key),
                   'archive': sorted(archive, key=ver_key)}
        try:
            self._supported_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._supported_cache_path.with_name(
                self._supported_cache_path.name + '.tmp')
            tmp.write_text(json.dumps(payload, indent=2))
            os.replace(tmp, self._supported_cache_path)
        except OSError as e:
            self.alert(f'ERROR:Linux-Mint-Supported-cache: {self._describe_fetch_error(e)}')

    def _support_cache_load(self) -> tuple[set[str], set[str]] | None:
        try:
            raw = json.loads(self._supported_cache_path.read_text())
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, dict):
            return None
        for key in ('supported', 'archive'):
            values = raw.get(key)
            if (not isinstance(values, list) or not values
                    or not all(isinstance(v, str) and
                               re.fullmatch(r'\d+(?:\.\d+)*', v) for v in values)):
                return None
        supported, archive = set(raw['supported']), set(raw['archive'])
        # A newer supported version need not have appeared in the archive
        # snapshot yet. Keep the sets independent, just as on a fresh fetch.
        return supported, archive

    def _version_of(self, filename: str) -> str | None:
        m = self._VERSION_RE.search(filename)
        return m.group(1) if m else None

    def _listed_isos(self, ver: str) -> list[str] | None:
        """The ISOs listed in one version's own directory. None means the
        listing couldn't be read; an empty list means it has no ISOs, which
        alerts.

        Each directory has its own outage history. Sharing one counter
        lets a healthy current-directory fetch erase an older supported
        directory's persistent failure before it can reach the threshold.
        """
        if not self.fetch(f'https://pub.linuxmint.io/stable/{ver}/',
                          f'Linux-Mint-{ver}'):
            return None
        if not self.body_ok('pub.linuxmint.io'):
            return None
        # This listing is already scoped to the version's directory, so
        # (unlike Debian/Ubuntu) every ISO here belongs to it by
        # construction — no per-filename version filtering needed.
        isos = sorted(re.findall(r'href="(linuxmint-[^"]+\.iso)"', self._page))
        # Directory exists but lists no ISOs; structure drift.
        if not isos:
            self.alert(f'MALFORMED:Linux-Mint-{ver}')
        return isos

    def check(self) -> None:
        if not self.fetch('https://pub.linuxmint.io/stable/', 'Linux-Mint'):
            return
        if not self.body_ok('pub.linuxmint.io'):
            return

        # pub.linuxmint.io/stable/ lists a brand-new major as a bare,
        # dot-less directory (e.g. "23/") before its first point release
        # ("23.1/") exists -- [0-9]+\.[0-9]+ alone can't see that entry at
        # all, so the newest major would be silently invisible to this
        # checker until its first point release ships, potentially months
        # later. The trailing (?:\.[0-9]+)* makes the dotted part optional.
        versions = re.findall(r'href="([0-9]+(?:\.[0-9]+)*)/"', self._page)
        # Stable index structure could change; alert and bail if it does
        if not versions:
            self.alert('MALFORMED:Linux-Mint')
            return

        current = sorted(versions, key=ver_key)[-1]

        # Without this listing, only the current version's own files can't
        # be checked, so don't bail: alerts for the other releases have to
        # keep repeating. The failure itself isn't reported for a run or
        # two, so bailing made those runs look like a recovery.
        upstream_isos = self._listed_isos(current)
        # A brand-new directory can still be empty: nothing to mirror yet.
        # One that couldn't be read is no reason to doubt the release.
        current_is_empty = upstream_isos == []

        local_isos = sorted(self.iso_dir.glob('linuxmint-*.iso'))
        if not local_isos:
            self.alert('MISSING:linuxmint-*.iso')
            if not current_is_empty:
                self.alert(f'NEW:Linux-Mint-{current}')
            return

        # Reuse parsed versions for release presence, supported-release
        # checks, and cleanup instead of rescanning names for each release.
        local_versions = {p.name: self._version_of(p.name) for p in local_isos}
        local_by_version: dict[str | None, list[Path]] = {}
        for path in local_isos:
            local_by_version.setdefault(local_versions[path.name], []).append(path)
        local_current = local_by_version.get(current, [])

        if not local_current:
            # Nothing for the new release yet: one alert beats one per file.
            if not current_is_empty:
                self.alert(f'NEW:Linux-Mint-{current}')
        else:
            # Already partway through mirroring; fall back to per-file checks
            # so stragglers and orphans still surface individually.
            for iso in upstream_isos or ():
                self.check_iso(iso)

        upstream_set = set(upstream_isos or ())

        # download_all.php is the one-stop support anchor: it lists only
        # currently supported releases. Each listed version is tracked:
        # one with no local ISOs yet alerts NEW:Linux-Mint-VER, and once
        # any local file exists for it, per-file checks run against its
        # own directory (fetched lazily, so an unmirrored version costs
        # no extra request). Local ISOs of a version the page doesn't
        # list are past EOL and surface as EOL:Linux-Mint-VER, repeating
        # every run until the local files are removed.
        supported: set[str] | None = None
        eol_known: set[str] | None = None
        if self.fetch('https://linuxmint.com/download_all.php',
                      'Linux-Mint-Supported'):
            supported = self._parse_supported()
            if supported is not None:
                self._support_cache_save(supported, set(versions))
            else:
                self.alert('MALFORMED:Linux-Mint-Supported')
        if supported is None:
            cached = self._support_cache_load()
            if cached is not None:
                supported, eol_known = cached
                self._debug('supported releases from cache')
        # With no usable cache either, fail open: only current is tracked
        # and nothing counts as past EOL. Cached absence can classify only
        # archive versions already known when the cache was written.

        if supported is not None:
            for ver in sorted((supported & set(versions)) - {current}, key=ver_key):
                local_ver = local_by_version.get(ver, [])
                if not local_ver:
                    # Supported, but nothing mirrored for it yet.
                    self.alert(f'NEW:Linux-Mint-{ver}')
                    continue
                isos = self._listed_isos(ver)
                if not isos:
                    continue
                for iso in isos:
                    self.check_iso(iso)
                listed = set(isos)
                for path in local_ver:
                    if path.name not in listed:
                        # Dropped from this version's listing; keep visible
                        # individually.
                        self.alert(f'STALE:{path.name}')

        eol_versions: set[str] = set()
        for path in local_isos:
            if path.name in upstream_set:
                continue
            ver = local_versions[path.name]
            if ver is None:
                # Unparseable local file; keep visible individually.
                self.alert(f'STALE:{path.name}')
            elif ver == current:
                # Current-version file dropped from the listing; unusual
                # enough to keep visible individually. Without a listing,
                # nothing is known to have been dropped.
                if upstream_isos:
                    self.alert(f'STALE:{path.name}')
            elif (supported is not None and ver not in supported
                  and (eol_known is None or ver in eol_known)):
                # Past EOL per download_all.php; group per version.
                eol_versions.add(ver)

        for ver in sorted(eol_versions, key=ver_key):
            self.alert(f'EOL:Linux-Mint-{ver}')


class CachyChecker(Checker):
    """CachyOS — the current release from cachyos.org/download/; superseded local ISOs go stale.

    Alerts:
      NEW:cachyos-EDITION.iso     - current ISO not present on local disk
      ORPHAN:cachyos-EDITION.iso  - current ISO on disk but unknown to transmission
      STALE:cachyos-OLD.iso       - local ISO superseded by the current release
      MALFORMED:cachyos.org       - page returned no torrent URLs
    """

    def check(self) -> None:
        if not self.fetch('https://cachyos.org/download/', 'CachyOS'):
            return
        if not self.body_ok('cachyos.org'):
            return

        # The download page embeds torrent metadata in HTML-entity-encoded JSON props
        # on Astro island components; torrent_url values look like:
        #   torrent_url&quot;:[0,&quot;https://host/path/cachyos-NAME.torrent&quot;
        upstream_isos = sorted(
            iso + '.iso'
            for iso in re.findall(
                r'torrent_url&quot;:\[0,&quot;[^&]+/(cachyos-[^&]+)\.torrent&quot;',
                self._page,
            )
        )
        # Page structure could change; alert and bail if it does
        if not upstream_isos:
            self.alert('MALFORMED:cachyos.org')
            return

        # upstream_isos parsed fine, but if none of those names has the
        # usual form with a release date (e.g. a compound edition name like
        # "desktop-gnome" defeats the single-segment [^-]+ here), the naming
        # has changed, so say so. Unlike the upstream_isos guard above, this
        # doesn't return early: the per-file checks below only need real
        # filenames, which we do have, so bailing out entirely would throw
        # away detection they can still correctly do.
        if not any(re.fullmatch(r'cachyos-[^-]+-linux-\d+\.iso', iso)
                   for iso in upstream_isos):
            self.alert('MALFORMED:cachyos.org')

        # Name the missing file itself. Editions are released on their own
        # dates (2026-12-23: desktop 261123, handheld 260628), so an alert
        # with the newest date on the page can name a release that is
        # already mirrored while a different edition is the one missing.
        for iso in upstream_isos:
            self.check_iso(iso)

        upstream_set = set(upstream_isos)
        for path in self.iso_dir.glob('cachyos-*.iso'):
            if not self._has_content(path):
                continue
            if path.name not in upstream_set:
                self.alert(f'STALE:{path.name}')


class ArchChecker(Checker):
    """Arch Linux — the current rolling release from archlinux.org/download/; superseded local ISOs go stale.

    Alerts:
      NEW:Arch-YYYY.MM.DD              - current release not present on local disk
      ORPHAN:archlinux-YYYY-x86_64.iso - current ISO on disk but unknown to transmission
      STALE:archlinux-OLD-x86_64.iso   - local ISO superseded by a newer release
    """

    def check(self) -> None:
        if not self.fetch('https://archlinux.org/download/', 'Arch'):
            return
        if not self.body_ok('archlinux.org'):
            return

        m = re.search(r'Current Release:</strong> (\d{4}\.\d{2}\.\d{2})', self._page)
        # Page structure could change; alert and bail if it does
        if not m:
            self.alert('MALFORMED:archlinux.org')
            return

        current_release = m.group(1)
        current_iso = f'archlinux-{current_release}-x86_64.iso'

        self.check_iso(current_iso, f'NEW:Arch-{current_release}')

        for path in self.iso_dir.glob('archlinux-*.iso'):
            if not self._has_content(path):
                continue
            if path.name != current_iso:
                self.alert(f'STALE:{path.name}')


class FedoraChecker(Checker):
    """Fedora — stable release versions and their torrent directories from torrent.fedoraproject.org/torrents.json (pre-releases like 45_Beta are ignored).

    Only stable (bare-integer) tracker versions are considered; pre-release
    entries (45_Alpha, 45_Beta, 45_RC1, ...) are skipped entirely so a beta
    landing does not alert and its final replacement does not read as a drop.

    Version-level alerts:
      NEW:Fedora-VER     - version appeared in JSON but no local directories exist yet
      DROPPED:Fedora-VER - local directories exist for a version absent from the JSON

    Per-torrent alerts (only once at least one local directory exists for a version):
      NEW:DIR    - torrent directory absent from disk and unknown to transmission
      ORPHAN:DIR - torrent directory present on disk but unknown to transmission
      STALE:DIR  - torrent directory present on disk but removed from the tracker

      MALFORMED:Fedora-Tracker - the JSON is unusable, or has a version whose
                                 name is neither a release nor a pre-release;
                                 nothing is called DROPPED or STALE by it
    """

    def check(self) -> None:
        if not self.fetch('https://torrent.fedoraproject.org/torrents.json', 'Fedora'):
            return
        if not self.body_ok('torrent.fedoraproject.org'):
            return

        try:
            data = json.loads(self._page)
        # JSON structure could change; alert and bail if it does
        except json.JSONDecodeError:
            self.alert('MALFORMED:Fedora-Tracker')
            return

        # Normalize to version -> torrent names in one pass so the checks
        # below never touch raw JSON. The tracker JSON could be a dict
        # (a wrapped payload), carry non-dict entries, or have entries
        # without a usable string 'name' or a list 'torrents' -- any of
        # those would raise inside a bare comprehension and surface as an
        # EXCEPTION alert instead of the clean MALFORMED alert the rest
        # of the structure-change paths use. Malformed entries are skipped
        # individually so one bad entry can't take down the versions the
        # rest still describe; if nothing usable survives, the page has
        # changed shape. A malformed version is still present upstream,
        # however: missing metadata is not evidence its files were removed.
        torrents_by_version: dict[str, list[str]] = {}
        seen_versions: set[str] = set()
        incomplete_versions: set[str] = set()
        unidentified_versions = False
        for entry in data if isinstance(data, list) else []:
            if not isinstance(entry, dict):
                unidentified_versions = True
                continue
            name = entry.get('name')
            # Versions are named after a release ('45') or a pre-release
            # ('45_Beta'). Any other name could be a release under a new
            # scheme, such as 'Fedora 45': passing over it like a pre-release
            # would call that release DROPPED while it is still offered.
            if not isinstance(name, str) or not re.fullmatch(r'\d+(_.+)?', name):
                unidentified_versions = True
                continue
            seen_versions.add(name)
            torrents = entry.get('torrents')
            if not isinstance(torrents, list) or not torrents:
                incomplete_versions.add(name)
                continue
            usable = [
                t['torrent'] for t in torrents
                if isinstance(t, dict) and isinstance(t.get('torrent'), str)
                and t['torrent'].endswith('.torrent')
                and len(t['torrent']) > len('.torrent')
            ]
            if len(usable) != len(torrents):
                incomplete_versions.add(name)
            if usable:
                torrents_by_version.setdefault(name, []).extend(usable)

        if unidentified_versions or any(ver.isdigit() for ver in incomplete_versions):
            self.alert('MALFORMED:Fedora-Tracker')

        # Empty version map means the JSON structure changed
        if not torrents_by_version:
            self.alert('MALFORMED:Fedora-Tracker')
            return

        # Stable Fedora releases are the only versions we mirror, and on
        # the tracker they are always bare integers ('42', '43', '44' --
        # never dotted or lettered, confirmed against the live tracker).
        # Pre-releases appear as they land and roll off when the final
        # ships ('45_Alpha', '45_Beta', '45_RC1'), so they are skipped
        # entirely: alerting NEW when a beta lands and DROPPED when the
        # final replaces it would be pure noise around every release.
        # Filtering the tracker side to bare integers mirrors the digit-
        # only filter the local_versions scan below applies, so both sides
        # of every comparison use the same "is this a stable release"
        # test. (A tracker that currently lists no stable at all -- only
        # pre-releases -- is a transient state, not a shape change, so it
        # simply yields no versions; the empty-map check above is what
        # catches real structure drift.)
        tracker_versions = sorted(
            (ver for ver in torrents_by_version if ver.isdigit()),
            key=ver_key,
        )

        # Collect versions present in local directories. The trailing slash in
        # the glob pattern ensures we only match directories, not ISO files.
        # Fedora versions are always bare integers (confirmed against the
        # real tracker: '42', '43', '44', never dotted or lettered) --
        # filter to digit-only here so a stray directory missing its
        # trailing version number (e.g. a partial rename leaving behind
        # "Fedora-Workstation-Live-x86_64") can't have its last
        # hyphen-segment ("x86_64") mistaken for a version and produce a
        # spurious DROPPED:Fedora-x86_64 alert.
        local_versions = {
            dirpath.name.rsplit('-', 1)[-1]
            for dirpath in self.iso_dir.glob('Fedora-*-*/')
            if dirpath.is_dir() and dirpath.name.rsplit('-', 1)[-1].isdigit()
        }

        for ver in tracker_versions:
            local_ver_dirs = [d for d in self.iso_dir.glob(f'Fedora-*-{ver}/') if d.is_dir()]
            if not local_ver_dirs:
                self.alert(f'NEW:Fedora-{ver}')
                continue

            self._check_version(ver, sorted(torrents_by_version[ver]),
                                complete=(not unidentified_versions
                                          and ver not in incomplete_versions))

        # An entry with no usable identity could describe any local
        # version, or additional torrents in a valid sibling version.
        # Keep positive checks above, but no removal conclusion is sound
        # until every entry can at least be assigned to a version.
        for ver in local_versions:
            if not unidentified_versions and ver not in seen_versions:
                self.alert(f'DROPPED:Fedora-{ver}')

    def _check_version(self, ver: str, ver_torrents: list[str],
                       complete: bool = True) -> None:
        """Check individual torrents for a single Fedora version."""
        known_torrents = set(ver_torrents)
        for torrent in sorted(known_torrents):
            self.check_dir(torrent.removesuffix('.torrent'))

        # Valid entries can still reveal new/orphan torrents, but a broken
        # sibling item may be exactly the local file that appears absent.
        if not complete:
            return

        for dirpath in self.iso_dir.glob(f'Fedora-*-{ver}/'):
            directory = dirpath.name
            if f'{directory}.torrent' not in known_torrents:
                self.alert(f'STALE:{directory}')


class AlmaChecker(Checker):
    """AlmaLinux — new point releases, superseded local directories, and dropped majors from mirrors.almalinux.org/isos.html.

    Version-level alerts:
      NEW:AlmaLinux-MAJOR   - new major on isos.html with no local directories
      NEW:AlmaLinux-VER     - new point release on isos.html but not locally
      DROPPED:AlmaLinux-MAJ - local directories exist for a major absent from isos.html

    Per version+arch alerts:
      NEW:AlmaLinux-VER-ARCH    - expected directory absent from disk and transmission
      ORPHAN:AlmaLinux-VER-ARCH - directory present on disk but unknown to transmission
      STALE:AlmaLinux-VER-ARCH  - local directory superseded by a newer point release
                                 or its architecture removed upstream
    """

    def check(self) -> None:
        if not self.fetch('https://mirrors.almalinux.org/isos.html', 'AlmaLinux'):
            return
        if not self.body_ok('mirrors.almalinux.org'):
            return

        # Extract (version, arch) pairs from /isos/ARCH/VERSION.html links;
        # the regex captures (arch, version) so we swap on unpack. Versions
        # are exactly two numeric components: AlmaLinux follows the RHEL X.Y
        # convention (as CentOS and Rocky) and has never used a third.
        raw = re.findall(r'/isos/([^/]+)/([0-9]+\.[0-9]+)\.html', self._page)
        pairs = sorted(
            {(ver, arch) for arch, ver in raw},
            key=lambda p: ver_key(p[0]),
        )
        # Page structure could change; alert and bail if it does
        if not pairs:
            self.alert('MALFORMED:AlmaLinux-isos.html')
            return

        tracker_majors = sorted({ver.split('.')[0] for ver, _ in pairs}, key=int)

        local_majors = {
            dirpath.name.removeprefix('AlmaLinux-').split('.')[0]
            for dirpath in self.iso_dir.glob('AlmaLinux-*.*-*/')
            if dirpath.is_dir()
        }

        for major in tracker_majors:
            local_major_dirs = [
                d for d in self.iso_dir.glob(f'AlmaLinux-{major}.*-*/')
                if d.is_dir()
            ]
            if not local_major_dirs:
                self.alert(f'NEW:AlmaLinux-{major}')
                continue

            current_version = sorted(
                {ver for ver, _ in pairs if ver.split('.')[0] == major},
                key=ver_key,
            )[-1]
            current_arches = sorted(arch for ver, arch in pairs if ver == current_version)
            self._check_version(major, current_version, current_arches)

        for maj in local_majors:
            if maj not in tracker_majors:
                self.alert(f'DROPPED:AlmaLinux-{maj}')

    def _check_version(self, major: str, current_version: str, arches: list[str]) -> None:
        """Check a single AlmaLinux major version against local disk."""
        local_current = [
            d for d in self.iso_dir.glob(f'AlmaLinux-{current_version}-*/')
            if d.is_dir()
        ]
        if not local_current:
            self.alert(f'NEW:AlmaLinux-{current_version}')
        else:
            for arch in arches:
                self.check_dir(f'AlmaLinux-{current_version}-{arch}')

        # A version can stay current while an architecture is retracted.
        # The grouped older-version scan cannot see that change: compare
        # current directories with the complete expected names as well.
        expected = {f'AlmaLinux-{current_version}-{arch}' for arch in arches}
        for directory in local_current:
            if directory.name not in expected:
                self.alert(f'STALE:{directory.name}')

        # Group superseded point releases by version instead of alerting once
        # per arch directory (e.g. a 10.0 → 10.1 bump used to fire one STALE
        # per arch; this collapses it to a single STALE:AlmaLinux-10.0).
        stale_versions: set[str] = set()
        for dirpath in self.iso_dir.glob(f'AlmaLinux-{major}.*-*/'):
            if not dirpath.is_dir():
                continue
            ver = dirpath.name.removeprefix('AlmaLinux-').rsplit('-', 1)[0]
            if ver != current_version:
                stale_versions.add(ver)

        for ver in sorted(stale_versions, key=ver_key):
            self.alert(f'STALE:AlmaLinux-{ver}')


class ScheduleData(NamedTuple):
    """Per-line support end dates parsed off the schedule page: one map
    per support tier (line -> (year, month) the tier ends) plus the set
    of lines that are LTS (ESM mode needs to tell them apart from
    interims, which have no ESM tier of their own). Dates, not verdicts:
    the EOL set is always derived from these at run time (see
    _eol_from()), so cached data stays correct as the clock crosses each
    tier's end month.
    """
    std_end: dict[str, tuple[int, int]]
    esm_end: dict[str, tuple[int, int]]
    max_end: dict[str, tuple[int, int]]
    lts_lines: frozenset[str]


class UbuntuChecker(Checker):
    """Ubuntu — active release lines from torrent.ubuntu.com/tracker_index; past-EOL lines excluded.

    Unlike Debian/Mint, Ubuntu runs multiple release lines (X.Y) at once —
    typically an LTS plus the current interim release — so there's no single
    global "current version" to group around; grouping by the overall max
    would misclassify a perfectly current, unrelated line as stale the
    moment any other line advances. Each X.Y line is tracked and grouped
    independently instead. Currency within a line is per artifact, not per
    version: Canonical ships point releases that cover only some artifacts
    (2026-09: 24.04.5.1 was a desktop-only bugfix that replaced just the
    24.04.5 desktop-amd64 ISO, leaving every 24.04.5 live-server/flavor
    ISO current), so each artifact signature — the filename with its
    version blanked, see _artifact_key — carries its own max current
    version, and the union of those is what the alert logic below treats
    as "current".

    "Current" always means the newest *listed* revision of an artifact,
    and the mirror holds exactly one revision per artifact: Canonical
    keeps superseded point releases on the tracker for a while (2026-09:
    ubuntu-26.04-desktop-amd64.iso and ubuntu-24.04.4's ISOs still sit
    there next to their 26.04.1 / 24.04.5 successors), so a listed-but-
    older revision of an artifact is never a fetch target, and an
    on-disk copy of one is an accidental duplicate to clean up, not
    currency. A superseded point release stays current only for the
    artifacts it never covered — the arm64 live-server builds that
    existed at 24.04.4 but were never cut at 24.04.5 keep 24.04.4
    current alongside 24.04.5.1.

    Canonical keeps past-EOL releases on the tracker (12.04.5 has sat
    there since 2017), so a past-EOL line's unmirrored point release
    would alert NEW:Ubuntu-VER on every run. Each line is therefore
    cross-checked against Canonical's support schedule (ubuntu.com/
    project/docs/release-team/list-of-releases/) and lines whose support
    has ended per _EOL_MODE are dropped before alerting. Local ISOs for
    a past-EOL line that is still listed on the tracker would otherwise
    be skipped by the stale scan as if they were current, so they are
    surfaced as EOL:Ubuntu-X.Y instead. When the schedule page is
    unfetchable or unparseable the checker falls back to the last
    successfully parsed schedule (cached on disk by a prior healthy run
    — see UBUNTU_EOL_CACHE_FILE) and re-derives the EOL verdict from
    its dates. Fetch failures use this cache silently for 72 hours;
    afterward they alert, but still use its dates. Without a usable
    cache, the checker alerts immediately and fails open.

    Version-level alerts (currency is per artifact signature — see
    _artifact_key — so a point release covering only some artifacts leaves
    the other artifacts' older version current):
      NEW:Ubuntu-VER   - a point release that is the newest listed version
                          for some artifact has no local ISOs yet
      STALE:Ubuntu-VER - local ISOs exist for a version no longer the
                          newest listed for any artifact in its line (a
                          fully superseded point release Canonical hasn't
                          pruned yet, or the whole line dropped from the
                          tracker)
      EOL:Ubuntu-X.Y   - local ISOs exist for a release line past EOL per
                          _EOL_MODE; repeats every run until the local
                          files are removed

    Per-file alerts (per-file checks run once at least one local ISO exists
    for a given current version; NEW/ORPHAN apply only to ISOs that are
    the newest listed revision of their artifact — an older listed
    revision is never a seeding candidate, so transmission not knowing
    about it is not an orphan):
      NEW:ISO    - tracker ISO absent from disk and unknown to transmission
      ORPHAN:ISO - tracker ISO present on disk but unknown to transmission
      STALE:ISO  - local ISO dropped from the tracker while still current
                   for some artifact (or unparseable) — e.g. an
                   artifact-specific point release replaced just this one
                   — or a listed-but-superseded revision of an artifact
                   whose version is still the newest listed for some other
                   artifact (an accidental on-disk duplicate)

      MISSING:*buntu*.iso      - no Ubuntu-family ISOs found on our disk at all
      MALFORMED:Ubuntu-Tracker - tracker page returned no ISOs, or none had a
                                  parseable version
      MALFORMED:Ubuntu-EOL     - support-schedule page returned no usable dates
                                  (a response the server marks X-Cache-Status:
                                  STALE or UPDATING is treated as an outage,
                                  not this). If the dates themselves are the
                                  problem, it says which, and what to do if
                                  they turn out to be right
      DOWN:Ubuntu-EOL (ubuntu.com) - the schedule fetch failed (or was
                                  served from an expired cache) and the
                                  cached schedule is missing, 72h+ old, or
                                  dated in the future; keyed on cache age
                                  rather than FAIL_THRESHOLD, so it can fire
                                  on the first failure
    """

    _VERSION_RE = re.compile(r'(\d+\.\d+(?:\.\d+)*)')
    # Month-year dates as written on the support-schedule page: "Apr 2019",
    # "Jul 2026", and the day-bearing variants older rows use ("Apr 28,
    # 2017", "Apr 13th, 2009"). Only month and year are kept; the day is
    # noise for comparing support windows.
    _SCHED_DATE_RE = re.compile(
        r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*'
        r'(?:\s+\d{1,2}(?:st|nd|rd|th)?\s*,?\s+)?\s*(\d{4})\b',
        re.IGNORECASE)
    _SCHED_TABLE_RE = re.compile(r'<table[^>]*>(.*?)</table>',
                                 re.DOTALL | re.IGNORECASE)
    _SCHED_ROW_RE   = re.compile(r'<tr[^>]*>(.*?)</tr>',
                                 re.DOTALL | re.IGNORECASE)
    _SCHED_CELL_RE  = re.compile(r'<t[dh][^>]*>(.*?)</t[dh]>',
                                 re.DOTALL | re.IGNORECASE)
    # How many years after a release its support can end, at most. The
    # longest so far are 15 for an LTS release, with every paid add-on, and
    # under 2 for an interim one, so there is room for Canonical to add more.
    _LTS_YEARS = 20
    _INTERIM_YEARS = 3
    # What ScheduleData's maps of dates are called in an alert, in order.
    _SCHED_TIERS = ('standard support', 'ESM', 'support')
    _SCHED_MONTHS = {
        'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
        'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
    }
    # Which tier of Canonical support expiring marks a release line as EOL:
    #   'standard' - end of standard support (9 months for interim releases)
    #   'esm'      - end of Expanded Security Maintenance (Ubuntu Pro);
    #                interims never get ESM and use their standard end
    #   'hard'     - the last of all tiers, including the paid legacy
    #                add-on; a line is dropped only when Canonical no
    #                longer supports it in any form
    #   'off'      - no filtering; track every line the tracker lists
    _EOL_MODE = 'hard'
    # Where the last-known-good parsed schedule is cached (see
    # UBUNTU_EOL_CACHE_FILE). A class attribute like _EOL_MODE so tests
    # can redirect it per-instance to a temp path without touching the
    # real one.
    _eol_cache_path: Path = UBUNTU_EOL_CACHE_FILE
    _EOL_CACHE_MAX_AGE = 72 * 60 * 60
    # How far a cache's mtime may sit in the future before it counts as
    # unknown rather than fresh: enough for filesystem timestamp rounding,
    # far short of the 72h window a clock that ran ahead could steal.
    _EOL_CACHE_CLOCK_SKEW = 5 * 60
    _DEFERRED_FAILURE_NAMES = frozenset({'Ubuntu-EOL'})
    # ubuntu.com's content cache sometimes answers the schedule page from
    # an expired entry (observed 2026-11-24: X-Cache-Status: STALE from
    # content-cache-il3/1, Last-Modified 2026-08-25, a copy that predates
    # the 26.10 row). That is an old page, not a changed one: fetch()
    # treats it as an unavailable upstream so the cached schedule stands
    # in and MALFORMED stays reserved for a page that really changed. A
    # stale copy can't seed an empty cache either. The tracker fetch
    # (torrent.ubuntu.com) keeps its old behavior.
    _STALE_IS_FAILURE_NAMES = frozenset({'Ubuntu-EOL'})

    def _version_of(self, filename: str) -> str | None:
        m = self._VERSION_RE.search(filename)
        return m.group(1) if m else None

    def _line_of(self, version: str) -> str:
        """Reduce a full X.Y(.Z) version to its X.Y release line."""
        return '.'.join(version.split('.')[:2])

    def _artifact_key(self, iso: str) -> str:
        """Filename with its version substring blanked out — the artifact's identity.

        ISOs that differ only in version are the same artifact (ubuntu-
        24.04.5-desktop-amd64.iso and ubuntu-24.04.5.1-desktop-amd64.iso
        both key to ubuntu-{VER}-desktop-amd64.iso), while differently
        shaped filenames (live-server, the flavors, other arches) stay
        distinct. The blanked substring is exactly the one _version_of
        extracts — same regex, first match — so the key and the version
        can never disagree, even for a hypothetical name with several
        dotted-number runs.
        """
        return self._VERSION_RE.sub('{VER}', iso, count=1)

    # Support-schedule parsing. The page is server-rendered static HTML; the
    # four tables we care about are identified by their header cells rather
    # than their position, so a re-ordered layout still parses:
    #   LTS     - Version|...|End of Standard Support|End of Life
    #             (one row per point release; the End of Life column is the
    #             last tier of any kind, i.e. the legacy add-on end)
    #   ESM     - Version|Detailed ESM coverage|...|End of Life
    #   LEGACY  - Version|Detailed Legacy coverage|...|End of Life
    #   PAST    - Version|Code name|...|End of Life
    #             (interims, whose End of Life is their 9-month standard
    #             end, plus 12.04's rows, which the LTS table doesn't carry)

    def _sched_cells(self, row_html: str) -> list[str]:
        """Cell texts of one <tr> row: inner tags stripped, whitespace collapsed."""
        return [' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', cell)).split())
                for cell in self._SCHED_CELL_RE.findall(row_html)]

    def _sched_ym(self, cell: str) -> tuple[int, int] | None:
        """First (year, month) found in a schedule cell, else None."""
        m = self._SCHED_DATE_RE.search(cell)
        if not m:
            return None
        return (int(m.group(2)), self._SCHED_MONTHS[m.group(1).lower()[:3]])

    def _sched_update(self, ends: dict[str, tuple[int, int]], line: str,
                      ym: tuple[int, int] | None) -> None:
        """Keep the latest (year, month) per line in ends."""
        if ym is not None and (line not in ends or ym > ends[line]):
            ends[line] = ym

    def _implausible_end(self, data: ScheduleData) -> str:
        """Which support end can't be right, or '' if all of them can.

        A typo on the page has to be caught before it is cached. A date
        that is too late is otherwise accepted as an extension, and then
        the corrected page looks like it shortened support, so every run
        alerts until the wrong date has passed (see _lost_support). Meanwhile
        a release past its support counts as supported, and its ISOs as NEW.
        """
        for tier, ends in zip(self._SCHED_TIERS, data[:3]):
            for line, (year, month) in ends.items():
                released, spring_or_fall = line.split('.')
                # LTS releases are the spring ones of even years.
                longest = (self._LTS_YEARS if int(released) % 2 == 0 and spring_or_fall != '10'
                           else self._INTERIM_YEARS)
                if not 0 <= year - (2000 + int(released)) <= longest:
                    return f"{line} {tier} can't end in {year:04d}-{month:02d}"
        return ''

    def _lost_support(self, cached: ScheduleData, data: ScheduleData,
                      now: tuple[int, int]) -> str:
        """How the page falls short of the cache, or '' if it doesn't.

        Losing or shortening an unexpired tier is suspicious, even if other
        rows and all table headers survived: ubuntu.com has several caches,
        and not every old copy is marked as one. max_end combines all
        tables: a lost legacy row can leave the same key backed only by an
        earlier, expired ESM date. Flag genuine upstream cuts too rather
        than silently making an active line eligible for cleanup. Nothing
        but deleting the cache accepts those, so say how.

        Compare each tier's end month rather than the whole line: ESM can
        expire while legacy support remains active.
        """
        lost: dict[str, str] = {}
        for tier, old, new in zip(self._SCHED_TIERS, cached[:3], data[:3]):
            for line, end in old.items():
                if end >= now and (line not in new or new[line] < end):
                    # Once per line. The last tier decides when it is EOL.
                    what = ('now ends {:04d}-{:02d}'.format(*new[line]) if line in new
                            else 'is no longer listed')
                    lost[line] = f'{line} {tier} {what}, was ' + '{:04d}-{:02d}'.format(*end)
        if not lost:
            return ''
        shown = [lost[line] for line in sorted(lost, key=ver_key, reverse=True)]
        if len(shown) > 3:
            shown[3:] = [f'and {len(shown) - 3} more']
        return (f"{'; '.join(shown)}. An old copy of the page can cause this. "
                f'If it lasts and is right, delete {self._eol_cache_path}')

    def _eol_lines(
        self, now: tuple[int, int] | None = None,
        now_ts: float | None = None,
    ) -> set[str] | None:
        """Release lines (X.Y) whose Canonical support has ended per
        _EOL_MODE, parsed off the support-schedule page.

        now is an injectable (year, month) clock, defaulting to the real
        current month. Tests pin it so date-sensitive assertions don't
        rot as fixture expirations pass on the real calendar. now_ts is
        the matching Unix-timestamp clock for the 72-hour cache-age
        rule (see _eol_cache_age), defaulting to time.time().

        The live page is parsed fresh every run and the parsed dates
        are cached on disk as a side effect (_eol_cache_save); if the
        page is unfetchable, or yields no dates or doubtful ones —
        malformed pages still alert MALFORMED:Ubuntu-EOL — the
        last-known-good cached schedule is loaded and the verdict
        re-derived from its dates at the current clock. Fetch failures
        only alert if the cache is missing or at least 72 hours old. The
        cache stores dates, not a verdict, so EOL decisions still advance
        as the clock moves.

        Returns None only when the schedule is unusable AND no cached
        schedule exists: the caller then fails open and tracks every
        line the tracker lists. Lines the schedule doesn't mention
        (upcoming releases, or a restructured page) count as still
        active — we never drop a line we can't place.
        """
        if self._EOL_MODE == 'off':
            return set()
        if now is None:
            today = date.today()
            now = (today.year, today.month)
        data: ScheduleData | None = None
        cached = self._eol_cache_load()
        # A response marked STALE or UPDATING by ubuntu.com's content cache
        # comes back as a failed fetch (_STALE_IS_FAILURE_NAMES), so the
        # else-branch below alerts DOWN only if the cache is missing or
        # over 72 hours old.
        fetched = self.fetch('https://ubuntu.com/project/docs/release-team/'
                             'list-of-releases/', 'Ubuntu-EOL')
        if fetched:
            data = self._parse_schedule()
            problem = ''
            if data is not None:
                problem = self._implausible_end(data)
                if not problem and cached is not None:
                    problem = self._lost_support(cached, data, now)
                if problem:
                    data = None
                elif cached is not None:
                    # Pruning expired rows must not freeze every subsequent
                    # update: retain those dates so old tracker ISOs stay
                    # EOL, while fresh values replace cached dates for
                    # present rows.
                    data = ScheduleData(
                        std_end=cached.std_end | data.std_end,
                        esm_end=cached.esm_end | data.esm_end,
                        max_end=cached.max_end | data.max_end,
                        # As for the dates, the page decides for the lines
                        # it still has. Older caches list interims as LTS.
                        lts_lines=(cached.lts_lines - set(data.std_end)) | data.lts_lines)
            if data is not None:
                # Side effect only: a later run whose fetch or parse
                # fails falls back to this. Never blocks the verdict.
                try:
                    self._eol_cache_save(data)
                except OSError as e:
                    self.alert(f'ERROR:Ubuntu-EOL-cache: {self._describe_fetch_error(e)}')
            else:
                # The page is malformed, has a date that can't be right, or
                # lost/shortened unexpired support. Alert rather than silently
                # disabling the filter, even though the cached schedule below
                # rescues this run's verdict -- the broken page is still worth
                # surfacing.
                self.alert('MALFORMED:Ubuntu-EOL' + (f': {problem}' if problem else ''))
        else:
            # An HTTP failure is different from malformed HTML. Continue
            # trying upstream on every run, but alert only when the last
            # valid cache is missing or at least 72 hours old.
            age = self._eol_cache_age(now_ts) if cached is not None else None
            if cached is None:
                freshness = 'no usable cached schedule'
            elif age is None:
                freshness = 'cache age unavailable'
            elif age < 0:
                freshness = 'cached schedule is dated in the future'
            elif age >= self._EOL_CACHE_MAX_AGE:
                freshness = f'cached schedule is {age / 3600:.1f}h old (72h limit)'
            else:
                freshness = None
            if freshness is not None:
                reason = self._last_failure_reason or 'fetch failed'
                count = self._failures.count('Ubuntu-EOL')
                attempts = f' ({count} consecutive failures)' if count else ''
                self.alert(f'DOWN:Ubuntu-EOL (ubuntu.com): {reason}'
                           f'{attempts}; {freshness}')
        if data is None:
            data = cached
            self._debug('EOL schedule from cache' if data is not None
                        else 'EOL schedule unavailable')
        if data is None:
            return None
        return self._eol_from(data, now)

    def _parse_schedule(self) -> ScheduleData | None:
        """Parse the four support-schedule tables on self._page into the
        per-line support end dates -- the raw material for the EOL
        verdict, which _eol_from() derives itself at whatever clock it's
        called with. Returns None when the page carries no usable dates
        or when table/row coverage is incomplete; the caller reports
        MALFORMED:Ubuntu-EOL and retains the last healthy cache.
        """
        std_end: dict[str, tuple[int, int]] = {}  # standard support
        esm_end: dict[str, tuple[int, int]] = {}  # ESM / Ubuntu Pro
        max_end: dict[str, tuple[int, int]] = {}  # last tier of any kind
        lts_lines: set[str] = set()
        seen: dict[str, set[str]] = {}
        dated: dict[str, set[str]] = {}

        for table in self._SCHED_TABLE_RE.findall(self._page):
            rows = self._SCHED_ROW_RE.findall(table)
            if not rows:
                continue
            header = ' '.join(self._sched_cells(rows[0])).lower()
            hcols = [' '.join(c.split()).lower()
                     for c in self._sched_cells(rows[0])]
            std_col = next((i for i, c in enumerate(hcols)
                            if 'end of standard support' in c), None)
            eol_col = next((i for i, c in enumerate(hcols)
                            if c == 'end of life'), None)
            if 'end of standard support' in header and 'end of life' in header:
                kind = 'LTS'
            elif 'detailed esm coverage' in header:
                kind = 'ESM'
            elif 'detailed legacy coverage' in header:
                kind = 'LEGACY'
            elif 'code name' in header and 'end of life' in header:
                kind = 'PAST'
            else:
                continue
            if len(re.findall(r'<tr\b', table, re.IGNORECASE)) != len(rows):
                return None
            seen.setdefault(kind, set())
            dated.setdefault(kind, set())
            for row in rows[1:]:
                cells = self._sched_cells(row)
                if not cells:
                    continue
                m = re.search(r'(\d{1,2}\.\d{2})', cells[0])
                if not m:
                    continue
                line = m.group(1)
                seen[kind].add(line)
                if eol_col is None or eol_col >= len(cells):
                    return None
                eol_ym = self._sched_ym(cells[eol_col])
                # Blank cells are real on historical point-release rows;
                # another row for that same line carries the date. A
                # nonempty unparseable date is structure drift, however.
                if cells[eol_col] and eol_ym is None:
                    return None
                if eol_ym is not None:
                    dated[kind].add(line)
                if kind == 'LTS':
                    # This table also has the current interim release, which
                    # never gets ESM. Only LTS versions say so in their name.
                    if re.search(r'\bLTS\b', cells[0], re.IGNORECASE):
                        lts_lines.add(line)
                    if std_col is None or std_col >= len(cells):
                        return None
                    std_ym = self._sched_ym(cells[std_col])
                    if cells[std_col] and std_ym is None:
                        return None
                    self._sched_update(std_end, line, std_ym)
                    self._sched_update(max_end, line, eol_ym)
                elif kind == 'ESM':
                    lts_lines.add(line)
                    self._sched_update(esm_end, line, eol_ym)
                    self._sched_update(max_end, line, eol_ym)
                elif kind == 'LEGACY':
                    lts_lines.add(line)
                    self._sched_update(max_end, line, eol_ym)
                else:  # PAST
                    self._sched_update(std_end, line, eol_ym)
                    self._sched_update(max_end, line, eol_ym)

        if (set(seen) != {'LTS', 'ESM', 'LEGACY', 'PAST'}
                or any(not lines or not lines <= dated[kind]
                       for kind, lines in seen.items())
                or not seen.get('LTS', set()) <= set(std_end)):
            # All four tables are necessary: accepting just one surviving
            # table poisons the good cache and resurrects omitted EOL lines
            # as NEW on this run and on subsequent schedule outages.
            return None
        return ScheduleData(std_end=std_end, esm_end=esm_end,
                            max_end=max_end, lts_lines=frozenset(lts_lines))

    def _eol_from(self, data: ScheduleData,
                  now: tuple[int, int]) -> set[str]:
        """The EOL verdict for a parsed schedule: every line whose
        _EOL_MODE tier ended strictly before now. A pure function of its
        inputs -- no fetch, no cache, no clock read -- so the same
        cached dates re-derive a fresh verdict as the clock advances.
        """
        eol: set[str] = set()
        for line in set(data.std_end) | set(data.esm_end) | set(data.max_end):
            if self._EOL_MODE == 'standard':
                end = data.std_end.get(line)
            elif self._EOL_MODE == 'esm':
                end = data.esm_end.get(line)
                if end is None and line not in data.lts_lines:
                    # Interims get no ESM; their standard end is their
                    # only support window.
                    end = data.std_end.get(line)
            else:  # 'hard'
                end = data.max_end.get(line)
            if end is not None and end < now:
                eol.add(line)
        return eol

    # The on-disk cache holds exactly what _eol_cache_save() writes:
    # dates as [year, month] two-lists (JSON has no tuple), lts_lines as
    # a list (JSON has no set; sorted order keeps the file stable and
    # diff-friendly). _eol_cache_load() accepts only one of those
    # outputs and discards everything else -- the same "anything save()
    # didn't write starts fresh" stance as FailureTracker._load: a
    # corrupt cache is worse than no cache, since a wrong date would
    # silently misplace a line's EOL, whereas a missing one just fails
    # open for one run (self-healed by the next healthy parse).

    @staticmethod
    def _eol_ym_map(raw: object) -> dict[str, tuple[int, int]] | None:
        """Validate and convert one tier's raw JSON map of
        line -> [year, month], or None on any shape deviation: a value
        that isn't a two-element int list (bools rejected despite being
        an int subclass), a month outside 1..12, or a year outside
        1900..2100 (a zero or two-digit year would silently mark every
        line EOL)."""
        if not isinstance(raw, dict):
            return None
        out: dict[str, tuple[int, int]] = {}
        for line, ym in raw.items():
            if (not re.fullmatch(r'\d{1,2}\.\d{2}', line)
                    or not isinstance(ym, list) or len(ym) != 2
                    or any(not isinstance(x, int) or isinstance(x, bool)
                           for x in ym)
                    or not 1900 <= ym[0] <= 2100
                    or not 1 <= ym[1] <= 12):
                return None
            out[line] = (ym[0], ym[1])
        return out

    def _eol_cache_save(self, data: ScheduleData) -> None:
        """Persist a healthy parse for future fallbacks: the parsed
        dates, not the EOL verdict -- the verdict is a pure function of
        dates + clock + _EOL_MODE (see _eol_from) and must re-derive per
        run, else a line would stay "active" in the cache forever after
        its tier ends. Written via a same-directory temp file +
        os.replace() (atomic rename on POSIX), the same discipline as
        FailureTracker.save(): a crash mid-write would otherwise leave a
        truncated file for the next run to read.
        """
        self._eol_cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'std_end': {line: list(ym) for line, ym in data.std_end.items()},
            'esm_end': {line: list(ym) for line, ym in data.esm_end.items()},
            'max_end': {line: list(ym) for line, ym in data.max_end.items()},
            'lts_lines': sorted(data.lts_lines),
        }
        tmp = self._eol_cache_path.with_name(self._eol_cache_path.name + '.tmp')
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, self._eol_cache_path)

    def _eol_cache_age(self, now_ts: float | None = None) -> float | None:
        """Seconds since the last successfully saved valid schedule, as
        of now_ts (an injectable Unix timestamp; the real clock when
        None). None if the cache can't be stat()ed. Negative when its
        mtime is further in the future than _EOL_CACHE_CLOCK_SKEW.
        """
        if now_ts is None:
            now_ts = time.time()
        try:
            age = now_ts - self._eol_cache_path.stat().st_mtime
        except OSError:
            return None
        # This used to clamp every negative age to 0. A cache saved while
        # the clock ran days ahead (then corrected by NTP) therefore
        # looked fresh until real time caught up with its mtime, keeping
        # schedule outages silent for that long instead of 72 hours.
        # Forgive only a few minutes of skew; the caller alerts on the
        # rest, and the next healthy fetch rewrites the file at the
        # corrected time.
        if age < 0 and age >= -self._EOL_CACHE_CLOCK_SKEW:
            return 0.0
        return age

    def _eol_cache_load(self) -> ScheduleData | None:
        """Load the last successfully parsed schedule, or None if the
        cache is missing, unreadable, or in a shape _eol_cache_save()
        didn't write.
        """
        if not self._eol_cache_path.exists():
            return None
        try:
            raw = json.loads(self._eol_cache_path.read_text())
        except (json.JSONDecodeError, UnicodeError, OSError):
            return None
        if not isinstance(raw, dict):
            return None
        std_end = self._eol_ym_map(raw.get('std_end'))
        esm_end = self._eol_ym_map(raw.get('esm_end'))
        max_end = self._eol_ym_map(raw.get('max_end'))
        lts_raw = raw.get('lts_lines')
        if (std_end is None or esm_end is None or max_end is None
                or not isinstance(lts_raw, list)
                or not all(isinstance(line, str) and
                           re.fullmatch(r'\d{1,2}\.\d{2}', line) for line in lts_raw)):
            return None
        # _eol_cache_save() only ever persists a parse that found at
        # least one date (a no-date page never gets cached), so an
        # all-empty file is not one of its outputs: treat it as corrupt
        # rather than as "nothing is EOL".
        if not (std_end or esm_end or max_end):
            return None
        return ScheduleData(std_end=std_end, esm_end=esm_end,
                            max_end=max_end, lts_lines=frozenset(lts_raw))

    def check(self) -> None:
        if not self.fetch('https://torrent.ubuntu.com/tracker_index', 'Ubuntu'):
            return
        if not self.body_ok('torrent.ubuntu.com'):
            return

        # HTML whitespace is not a record boundary. A compacted table can
        # put stable and prerelease entries on one line; filtering that
        # whole line would hide stable targets and falsely mark them stale.
        # Whitespace around link text belongs to the HTML formatting, not
        # the local filename used for status matching and stale detection.
        upstream_isos = [
            iso.strip() for iso in re.findall(r'>([^<]+\.iso)\s*<', self._page)
            if not re.search(r'beta|snapshot', iso, re.IGNORECASE)
        ]
        # Page structure could change; alert and bail if it does
        if not upstream_isos:
            self.alert('MALFORMED:Ubuntu-Tracker')
            return

        upstream_versions_by_name = {iso: self._version_of(iso) for iso in upstream_isos}
        upstream_versions = set(upstream_versions_by_name.values())
        upstream_versions.discard(None)
        # Every filename failed to parse a version; structure may have changed
        if not upstream_versions:
            self.alert('MALFORMED:Ubuntu-Tracker')
            return

        # Drop lines whose support has ended per _EOL_MODE; _eol_lines()
        # falls back to the last successfully parsed schedule (cached on
        # disk by a prior healthy run) when the page is unfetchable or
        # unparseable, and returns None only when no such cache exists --
        # in which case fail open and track everything. `or set()`
        # normalizes that None to an empty set so the stale scan below
        # can test membership unconditionally (no EOL flagging when
        # there is no usable schedule at all, or the mode is 'off').
        eol_lines = self._eol_lines() or set()
        if eol_lines:
            upstream_versions = {
                v for v in upstream_versions
                if self._line_of(v) not in eol_lines
            }
            if not upstream_versions:
                # A healthy schedule always leaves the current release
                # active. If filtering removed every line, the schedule
                # data is suspect (e.g. a restructured page shifted our
                # columns); track everything rather than go silent.
                # The local cleanup scan must use the same fallback:
                # retaining eol_lines here would classify the very line
                # restored as a NEW target as EOL at the same time.
                eol_lines = set()
                self.alert('MALFORMED:Ubuntu-EOL')
                upstream_versions = {
                    v for v in upstream_versions_by_name.values()
                    if v is not None
                }

        # Independently find the current (max) point release per
        # (line, artifact) pair — e.g. 24.04.3 and 25.10 can both be
        # current at once, and within one line a point release can exist
        # for only some artifacts: in 2026-09 Canonical shipped 24.04.5.1
        # as a desktop-only bugfix and pruned the 24.04.5 desktop ISO it
        # replaced, leaving every 24.04.5 live-server/flavor ISO current
        # alongside it. One version per line would mark the whole old
        # point release stale (grouped STALE:Ubuntu-24.04.5) even though
        # most of it is still on the tracker, so each artifact signature
        # (_artifact_key) carries its own currency verdict; the flat set
        # of all of them feeds the NEW/STALE logic below as before.
        current_by_artifact: dict[tuple[str, str], str] = {}
        iso_by_artifact: dict[tuple[str, str], str] = {}
        keys_by_iso: dict[str, tuple[str, str]] = {}
        for iso, v in upstream_versions_by_name.items():
            if v is None or v not in upstream_versions:
                # v is None: unparseable filename (the MALFORMED bails
                # above guarantee at least one parseable name, not all);
                # v not in upstream_versions: that line is past EOL per
                # _EOL_MODE, since upstream_versions is the filtered set
                # (or the fail-open rebuild of it).
                continue
            key = (self._line_of(v), self._artifact_key(iso))
            keys_by_iso[iso] = key
            if (key not in current_by_artifact
                    or ver_key(v) > ver_key(current_by_artifact[key])):
                current_by_artifact[key] = v
                iso_by_artifact[key] = iso
        current_versions = set(current_by_artifact.values())

        # The upstream ISOs the mirror should actually hold: the newest
        # listed revision of each artifact. Canonical keeps superseded
        # point releases listed for a while (2026-09: ubuntu-26.04- and
        # ubuntu-24.04.4-desktop-amd64.iso still sit on the tracker next
        # to their 26.04.1 / 24.04.5.1 successors), so "listed" alone
        # never makes an ISO a target — the mirror holds exactly one
        # revision per artifact, its newest. The per-file NEW/ORPHAN
        # branch iterates only these (an older listed revision is neither
        # fetch material nor a seeding candidate, so transmission not
        # knowing about it is not an orphan); the stale scan below applies
        # the same rule in reverse to name accidental on-disk duplicates.
        target_by_version: dict[str, list[str]] = {}
        for key, iso in iso_by_artifact.items():
            target_by_version.setdefault(current_by_artifact[key], []).append(iso)

        local_isos = sorted(self.iso_dir.glob('*buntu*.iso'))
        if not local_isos:
            self.alert('MISSING:*buntu*.iso')
            for ver in current_versions:
                self.alert(f'NEW:Ubuntu-{ver}')
            return

        local_versions = {p.name: self._version_of(p.name) for p in local_isos}
        local_by_version: dict[str | None, list[Path]] = {}
        for path in local_isos:
            local_by_version.setdefault(local_versions[path.name], []).append(path)
        for current_version in current_versions:
            local_current = local_by_version.get(current_version, [])
            if not local_current:
                # Nothing for this line's new release yet: one alert beats one per file.
                self.alert(f'NEW:Ubuntu-{current_version}')
            else:
                # Already partway through mirroring this line; fall back to
                # per-file checks so stragglers and orphans still surface
                # individually, scoped to just this line's current version.
                # Targets only: an older listed revision of an artifact is
                # never a fetch target (the mirror holds one revision per
                # artifact — its newest) and transmission is only expected
                # to know the ISOs we actually seed, so it can neither NEW
                # nor ORPHAN from here.
                for iso in target_by_version[current_version]:
                    self.check_iso(iso)

        upstream_set = set(upstream_isos)
        stale_versions: set[str] = set()
        eol_lines_present: set[str] = set()
        for path in local_isos:
            ver = local_versions[path.name]
            line = self._line_of(ver) if ver is not None else None
            if line is not None and line in eol_lines:
                # Canonical keeps past-EOL ISOs on the tracker, so the
                # upstream_set skip below would hide them; flag the line
                # (grouped) until the local files are removed.
                eol_lines_present.add(line)
                continue
            if path.name in upstream_set:
                if ver is not None:
                    # Listed upstream is not the same as current: Canonical
                    # keeps superseded point releases listed for a while
                    # (2026-09: 26.04's and 24.04.4's ISOs sit next to
                    # their successors), so a local file whose artifact has
                    # since advanced is an accidental on-disk duplicate —
                    # cleanup, not currency. The index is always present:
                    # the file's name is upstream and its line is not EOL
                    # (that branch continued above), so the max loop
                    # processed its artifact key.
                    newest = current_by_artifact[keys_by_iso[path.name]]
                    if newest != ver:
                        # Older listed revision of its own artifact.
                        # Per-file when the version is still the newest
                        # listed for some other artifact (a grouped
                        # STALE:Ubuntu-VER would claim the whole point
                        # release is dead, which it isn't); grouped when
                        # no artifact still carries it (the whole point
                        # release is superseded — one cleanup alert for it
                        # instead of one per leftover file).
                        if ver in current_versions:
                            self.alert(f'STALE:{path.name}')
                        else:
                            stale_versions.add(ver)
                continue
            if ver is not None and ver not in current_versions:
                # Superseded for every artifact in its line, or the whole
                # line is gone from the tracker; either way, group instead
                # of one alert per file.
                stale_versions.add(ver)
            else:
                # Still-current-for-some-artifact (or unparseable) file
                # dropped from the tracker — e.g. an artifact-specific
                # point release replaced just this one ISO; unusual enough
                # to keep visible individually. torrent.ubuntu.com
                # tracks all official flavors (kubuntu, xubuntu, lubuntu,
                # edubuntu, ubuntu-mate/budgie/gnome/unity/cinnamon/kylin/studio,
                # ubuntu-mini-iso, mythbuntu, ...), confirmed directly against
                # the live tracker_index -- not just plain ubuntu-*.iso -- so
                # there's no reason to special-case the prefix here.
                self.alert(f'STALE:{path.name}')

        for ver in sorted(stale_versions, key=ver_key):
            self.alert(f'STALE:Ubuntu-{ver}')
        for line in sorted(eol_lines_present, key=ver_key):
            self.alert(f'EOL:Ubuntu-{line}')


class ProxmoxChecker(Checker):
    """Proxmox VE — every ISO the proxmox.com downloads page offers, in all architectures.

    Filenames are taken verbatim from the enterprise.proxmox.com/iso/*.iso
    download hrefs rather than reconstructed from version strings, so every
    architecture the page offers (x86_64, arm64) is tracked as its own ISO.

    Alerts:
      NEW:proxmox-ve_X.Y-Z[-ARCH] - ISO on page but no local copy exists
      ORPHAN:proxmox-ve_X.Y-Z.iso - ISO on disk but unknown to transmission
      STALE:proxmox-ve_X.Y-Z.iso  - local ISO superseded within its major series
      DROPPED:Proxmox-MAJOR       - local ISOs exist for a major absent from the page
    """

    def check(self) -> None:
        url = 'https://www.proxmox.com/en/downloads/proxmox-virtual-environment'
        if not self.fetch(url, 'Proxmox'):
            return
        if not self.body_ok('www.proxmox.com'):
            return

        # The page's download buttons link the exact ISO filenames, e.g.
        # https://enterprise.proxmox.com/iso/proxmox-ve_9.2-1-arm64.iso
        # (plus a sibling .iso.torrent per entry, which the .iso$ anchor
        # excludes). Parsing hrefs instead of reconstructing names from
        # version strings keeps every offered architecture in scope.
        versions = sorted(set(re.findall(
            r'enterprise\.proxmox\.com/iso/(proxmox-ve_[\w.\-]+\.iso)"',
            self._page)),
            key=ver_key,
        )
        # Page structure could change; alert and bail if it does
        if not versions:
            self.alert('MALFORMED:Proxmox-Downloads')
            return

        # The extraction regex above only guarantees the "proxmox-ve_"
        # prefix, not a digit right after it (its character class also
        # matches letters), so a malformed upstream filename (e.g.
        # "proxmox-ve_beta.iso") must be skipped for major purposes rather
        # than crash the whole checker on None.group(1) -- the same
        # tolerance the local-file branch below applies to disk files.
        page_majors = set()
        for v in versions:
            match = re.match(r'proxmox-ve_(\d+)', v)
            if match:
                page_majors.add(match.group(1))

        for iso in versions:
            self.check_iso(iso, f'NEW:{iso.removesuffix(".iso")}')

        # A local ISO *newer* than anything the page offers falls into the
        # STALE/DROPPED branches below. That's intended: this mirror only
        # ever fetches what the page currently lists, so local-newer can
        # only mean upstream retracted a release -- exactly what we want
        # surfaced, not suppressed.
        for path in self.iso_dir.glob('proxmox-ve_*.iso'):
            if not self._has_content(path):
                continue
            if path.name in versions:
                continue
            m = re.match(r'proxmox-ve_(\d+)', path.name)
            major = m.group(1) if m else None
            if major and major in page_majors:
                self.alert(f'STALE:{path.name}')
            else:
                self.alert(f'DROPPED:Proxmox-{major or "unknown"}')


class DebianChecker(Checker):
    """Debian — the current point release from cdimage.debian.org's torrent listing (via rsync).

    Every debian/debian-edu/debian-live/debian-mac filename (flat installer
    ISOs, live spins, and the 22-disc source set) carries the same point
    release, e.g. debian-13.6.0-amd64-DVD-1.iso or
    debian-live-13.6.0-amd64-kde.iso. Unlike Fedora/AlmaLinux there's no
    upstream JSON/HTML giving us that version directly, so it's pulled out
    of each filename with a regex instead.

    Version-level alerts:
      NEW:Debian-VER   - current release has no matching ISOs on disk yet
      STALE:Debian-VER - local ISOs exist for a version no longer on the tracker

    Per-file alerts (only once at least one local ISO matches the current version):
      NEW:ISO    - tracker ISO absent from disk and unknown to transmission
      ORPHAN:ISO - tracker ISO present on disk but unknown to transmission
      STALE:ISO  - current-version (or unparseable) local ISO dropped from the tracker

      MISSING:debian-*.iso     - no Debian ISOs found on our disk at all
      MALFORMED:Debian-Tracker - rsync ran but returned no .torrent filenames,
                                  or no filename had a parseable version
    """

    # Seconds before the rsync listing is killed and counted as a failure.
    _RSYNC_TIMEOUT = 60

    # The point release is the only dotted numeric run in these filenames; a
    # fixed prefix offset doesn't work since "-edu"/"-live"/"-mac" and the
    # "source" DVDs shift where it falls, so search for it instead.
    _VERSION_RE = re.compile(r'(\d+\.\d+(?:\.\d+)*)')

    def _version_of(self, filename: str) -> str | None:
        m = self._VERSION_RE.search(filename)
        return m.group(1) if m else None

    def check(self) -> None:
        # Filter rules are order-dependent: include directories so rsync recurses,
        # include .torrent files, then exclude everything else
        try:
            result = subprocess.run(
                [
                    'rsync', '--list-only', '--no-motd', '-r',
                    '--include=*/',
                    '--include=*.torrent',
                    '--exclude=*',
                    'rsync://cdimage.debian.org/debian-cd/',
                ],
                capture_output=True,
                text=True,
                timeout=self._RSYNC_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            self._record_failure(
                'Debian', 'cdimage.debian.org',
                f'rsync timed out after {self._RSYNC_TIMEOUT}s')
            return

        if result.returncode != 0:
            # rsync's own diagnosis is on stderr ("Connection refused
            # (111)", "@ERROR: max connections reached", "timeout in data
            # send/receive"). The first non-blank line is the specific one;
            # the trailing "rsync error: ... (code N)" line only restates
            # the exit code, which is reported separately.
            stderr_lines = [ln.strip() for ln in result.stderr.splitlines()
                            if ln.strip()]
            detail = stderr_lines[0][:200] if stderr_lines else 'no stderr output'
            self._record_failure(
                'Debian', 'cdimage.debian.org',
                f'rsync exit {result.returncode}: {detail}')
            return

        self._failures.clear('Debian')

        upstream_isos = sorted({
            line.split()[-1].rsplit('/', 1)[-1].removesuffix('.torrent')
            for line in result.stdout.splitlines()
            if line.endswith('.torrent')
        })
        # rsync succeeded but returned no .torrent files; structure may have changed
        if not upstream_isos:
            self.alert('MALFORMED:Debian-Tracker')
            return

        upstream_by_version: dict[str | None, list[str]] = {}
        for iso in upstream_isos:
            upstream_by_version.setdefault(self._version_of(iso), []).append(iso)
        upstream_versions = set(upstream_by_version)
        upstream_versions.discard(None)
        # Every filename failed to parse a version; structure may have changed
        if not upstream_versions:
            self.alert('MALFORMED:Debian-Tracker')
            return
        current_version = sorted(upstream_versions, key=ver_key)[-1]

        local_isos = sorted(self.iso_dir.glob('debian-*.iso'))
        if not local_isos:
            self.alert('MISSING:debian-*.iso')
            self.alert(f'NEW:Debian-{current_version}')
            return

        local_versions = {p.name: self._version_of(p.name) for p in local_isos}
        local_current = [p for p in local_isos if local_versions[p.name] == current_version]

        if not local_current:
            # Nothing for the new release yet: one alert beats one per file.
            self.alert(f'NEW:Debian-{current_version}')
        else:
            # Already partway through mirroring the current release (or it's
            # been fully mirrored); fall back to per-file checks so stragglers
            # and orphans still surface individually.
            for iso in upstream_by_version[current_version]:
                self.check_iso(iso)

        upstream_set = set(upstream_isos)
        stale_versions: set[str] = set()
        for path in local_isos:
            if path.name in upstream_set:
                continue
            ver = local_versions[path.name]
            if ver is not None and ver != current_version:
                # Whole prior release superseded; group instead of one alert per file.
                stale_versions.add(ver)
            else:
                # Current-version (or unparseable) local ISO dropped from the tracker;
                # unusual enough to keep visible individually.
                self.alert(f'STALE:{path.name}')

        for ver in sorted(stale_versions, key=ver_key):
            self.alert(f'STALE:Debian-{ver}')


#######################
# TRANSMISSION HEALTH #
#######################

class TrackerChecker(Checker):
    """Transmission — torrents their tracker keeps refusing, such as "not authorized"; a tracker that is down is not reported.

    Here "tracker" means the announce server named inside the .torrent,
    not the download pages the distro checkers read (which this file
    also calls trackers): Fedora's torrents.json and its tracker's
    whitelist are separate lists, and a torrent can be on one but not
    the other.

    Starts from the error Transmission keeps for each torrent, in the
    same transmission-remote --json --list snapshot every checker shares.
    Transmission sets error 2 ("Tracker returned an error: ..." in its
    web UI) when a tracker answers an announce with a failure reason or a
    non-200 HTTP status. It does so only for a torrent with a single
    tracker, because one dead tracker among several is too common to
    report (libtransmission/announcer.cc, 4.1.5). A multi-tracker
    torrent's refusals therefore stay invisible here.

    That error is what the tracker once answered, not what it answers
    now. Only a successful announce clears it, so a later try that times
    out or can't connect leaves the old refusal showing, and Transmission
    waits longer after each failure, up to two hours. In 2026-12 a Debian
    torrent showed "torrent not found" on 14 hourly runs in a row, which
    could equally have been a night of refusals or a single one followed
    by timeouts. So for torrents that show a refusal, each run has
    Transmission announce them again, waits for the answer, and judges
    only that. If the tracker has taken a torrent back, this also gets it
    announcing again, without an alert.

    A refusal is usually lasting. Fedora's tracker accepts only the info
    hashes on its whitelist and answers "Requested download is not
    authorized for use with this tracker." for any other: a retired
    torrent, a respin published under the same name (the distro checkers
    compare names, so they cannot see it), or one torrents.json lists but
    the tracker has not registered -- in 2026-12, the Fedora 45 x86_64
    Labs torrents created a week after the release. A refusal can also be
    brief, such as during a whitelist reload or before the tracker picks
    up a new torrent. So a torrent alerts only once its tracker has
    refused it on FAIL_THRESHOLD consecutive runs, counted per torrent in
    the failures file.

    Getting no answer says nothing about the torrent, so such a run
    doesn't count towards a streak. Neither does an HTTP 5xx, 429 or 408
    answer, which means the tracker is overloaded or down (a torrent
    showing one is left to Transmission's own retries, because an
    overloaded tracker should be asked less often, not more), nor a local
    error, which stops the torrent announcing.

    One or two such runs in a row leave the streak and its alert as they
    are: a tracker that misses some answers would otherwise look like it
    had taken the torrent back, over and over. FAIL_THRESHOLD in a row
    end both, because by then the tracker is down, and an outage is not
    reported (see below). If it still refuses the torrent once it is
    back, that has to last FAIL_THRESHOLD runs again.

    A clean announce ends the streak, even with a tracker warning, which
    arrives with a successful answer, and so does removing the torrent.
    Showing no error is not enough: Transmission also drops the error
    whenever it starts a torrent, so after a restart a refused one looks
    clean until its tracker answers. A torrent with a streak but no error
    is therefore looked up, and unless its latest announce succeeded, it
    is announced again and judged like the ones that show a refusal.

    A tracker that is down is deliberately not reported. A refusal is
    about one torrent, and can be repaired or reported upstream; an
    outage is only for the tracker's operator to fix, can last for days,
    and meanwhile a check that is already failing can't signal a new
    alert. An alert for it was added on 2026-12-22, when Debian's tracker
    left 44 of 46 torrents without an answer, and removed the day after:
    it still didn't answer, from another network either, and there was
    nothing to do about it. The web UI doesn't mark such torrents, but
    transmission-remote --torrent all --info-trackers shows how every
    torrent's latest announce went.

    Torrents named in TRACKER_EXCLUSIONS are skipped whatever the reason
    for the refusal: they aren't announced again, and any streak they had
    is dropped, so deleting an entry starts its count over.

    Alerts:
      TRACKER:NAME: REASON (N consecutive runs) - the tracker has refused
          the torrent on N consecutive runs, leaving out any where it gave
          no answer; "then no answer" follows N if this is one of those.
          Download the .torrent again: upstream may have re-issued it
          under the same name. If the fresh copy has the same info hash,
          report the refusal upstream; removing a torrent upstream still
          lists only trades this alert for NEW
      MALFORMED:Transmission-errors - the snapshot's error fields were
          missing or invalid, so no streak was counted or ended
      ERROR:transmission: DETAIL - Transmission couldn't be told to
          announce a refused torrent again, or be asked how that went, so
          no streak was counted or ended
    """

    # Counter names in the shared failures file are these prefixes plus the
    # exact torrent name: runs on which its tracker refused it, and runs
    # since then without an answer. No distro counter name has a colon.
    _COUNTER_PREFIX = 'Tracker:'
    _SILENT_PREFIX = 'Silent-tracker:'

    # tr_stat_errtype values (see _TORRENT_ERROR_CODES).
    _NO_ERROR = 0
    _TRACKER_WARNING = 1
    _TRACKER_ERROR = 2

    # Transmission's untranslated wording for a non-200 answer, e.g.
    # "Tracker HTTP response 503 (Service Unavailable)". A tracker that
    # closes the connection without answering gets status 0: "Tracker
    # HTTP response 0 (No Response)".
    _HTTP_STATUS_RE = re.compile(r'Tracker HTTP response (\d+) ')

    # Its untranslated result for an announce that never connected. One
    # that connected and then timed out sets last_announce_timed_out.
    _NO_CONNECTION = 'Could not connect to tracker'

    # Where --info-trackers has the fields of an Announce: each key in the
    # spelling of the JSON-RPC 2.0 envelope and of the legacy one
    # (libtransmission/api-compat.cc), and its type.
    _ANNOUNCE_FIELDS = (
        ('last_announce_time', 'lastAnnounceTime', int),
        ('last_announce_result', 'lastAnnounceResult', str),
        ('last_announce_succeeded', 'lastAnnounceSucceeded', bool),
        ('last_announce_timed_out', 'lastAnnounceTimedOut', bool),
    )

    # Transmission ignores a request to announce within two minutes of the
    # previous announce, so an answer that recent has to do. The other few
    # seconds allow for its clock, which it updates once a second.
    _RECENT = 125

    # How long to wait for new answers. Transmission gives an announce 45
    # seconds, and may first let a scrape finish, which gets 30.
    _ANSWER_TIMEOUT = 90

    @classmethod
    def _is_transient(cls, message: str) -> bool:
        """True for an overload or outage answer (5xx, 429, 408, or none
        at all), after which the tracker may well accept the torrent
        again."""
        match = cls._HTTP_STATUS_RE.match(message)
        if match is None:
            return False
        status = int(match.group(1))
        return status >= 500 or status in (0, 408, 429)

    @staticmethod
    def _one_line(reason: str) -> str:
        """Bound a reason to one line: it can be the tracker's own text."""
        return _printable(' '.join(reason.split()))[:200] or 'no reason given'

    @classmethod
    def _unanswered(cls, announce: Announce) -> bool:
        """True if the tracker didn't answer, or only that it is overloaded
        or down."""
        return (announce.timed_out or announce.result == cls._NO_CONNECTION
                or cls._is_transient(announce.result))

    @staticmethod
    def _unusable(torrent: TorrentState) -> ValueError:
        return ValueError('Transmission RPC response has no usable tracker details '
                          f'for torrent {torrent.id}')

    def _announces(self, torrent: TorrentState) -> list[Announce]:
        """Return the torrent's latest announce to each of its trackers."""
        # The reply has no name or ID to match rows by, so ask about one
        # torrent at a time. Transmission cuts the tracker's reason off at
        # 127 bytes, which can leave half a character at the end.
        rows = _rpc_torrents(_transmission_remote(
            '--json', '--torrent', str(torrent.id), '--info-trackers', errors='replace'))
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise self._unusable(torrent)
        trackers = rows[0].get('tracker_stats', rows[0].get('trackerStats'))
        if not isinstance(trackers, list):
            raise self._unusable(torrent)
        announces = []
        for tracker in trackers:
            if not isinstance(tracker, dict):
                raise self._unusable(torrent)
            values = [tracker.get(modern, tracker.get(legacy))
                      for modern, legacy, _ in self._ANNOUNCE_FIELDS]
            if any(type(value) is not kind
                   for value, (_, _, kind) in zip(values, self._ANNOUNCE_FIELDS)):
                raise self._unusable(torrent)
            announces.append(Announce(*values))
        return announces

    def _latest_announce(self, torrent: TorrentState) -> Announce:
        """Return the torrent's latest announce."""
        announces = self._announces(torrent)
        if not announces:
            raise self._unusable(torrent)
        # A torrent showing a tracker error normally has a single tracker,
        # but its list can be edited while the error is showing.
        return max(announces)

    def _is_clean(self, torrent: TorrentState) -> bool:
        """True if a torrent that shows no error has none because its
        tracker accepted it, not because Transmission has started it since
        (error().clear() in libtransmission/torrent.cc, 4.1.5). One with
        several trackers, or none left, counts as clean too: Transmission
        doesn't report refusals for those."""
        announces = self._announces(torrent)
        return len(announces) != 1 or announces[0].succeeded

    def _ask_again(self, torrents: list[TorrentState]) -> tuple[dict[str, str], set[str]]:
        """Have Transmission announce the torrents again, and wait for the
        answers. Returns the reason for each refusal, by torrent name, and
        the names of the torrents that got no answer.

        Anything unrecognized, such as a translated message, counts as a
        refusal: a needless alert is better than a refusal nobody hears
        about.
        """
        recent = time.time() - self._RECENT
        self._debug('waiting for the tracker to answer again')
        _transmission_remote(
            '--torrent', ','.join(str(torrent.id) for torrent in torrents), '--reannounce')
        refused: dict[str, str] = {}
        unanswered: set[str] = set()
        seconds_left = self._ANSWER_TIMEOUT
        for torrent in torrents:
            # They all announce at once, so the time spent waiting for one
            # counts for the rest. A paused torrent isn't announced and
            # uses up the time. Don't go by announce_state instead: it
            # stays "queued" once a tracker answers "unregistered torrent",
            # after which Transmission stops trying.
            announce = self._latest_announce(torrent)
            while announce.when < recent and seconds_left:
                time.sleep(1)
                seconds_left -= 1
                announce = self._latest_announce(torrent)
            if announce.when < recent or self._unanswered(announce):
                unanswered.add(torrent.name)
            elif not announce.succeeded:
                refused.setdefault(torrent.name, announce.result)
        return refused, unanswered

    def check(self) -> None:
        if self._torrent_states is None:
            # Unknown is not clean: leave every streak as it stands.
            self.alert('MALFORMED:Transmission-errors')
            return

        showing_refusal: list[TorrentState] = []
        showing_no_error: list[TorrentState] = []
        inconclusive: set[str] = set()
        for torrent in self._torrent_states:
            if torrent.name in TRACKER_EXCLUSIONS:
                # In neither set, so the loop below drops its streak.
                continue
            if torrent.code == self._NO_ERROR:
                # Nearly every torrent, so only look up the few that have
                # a streak to end.
                if self._failures.count(self._COUNTER_PREFIX + torrent.name):
                    showing_no_error.append(torrent)
            elif (torrent.code == self._TRACKER_ERROR
                    and not self._is_transient(torrent.message)):
                showing_refusal.append(torrent)
            elif torrent.code != self._TRACKER_WARNING:
                # A transient answer, or a local error that stopped the
                # torrent: no evidence either way.
                inconclusive.add(torrent.name)

        refused: dict[str, str] = {}
        try:
            to_ask = showing_refusal + [
                torrent for torrent in showing_no_error if not self._is_clean(torrent)]
            if to_ask:
                refused, unanswered = self._ask_again(to_ask)
                inconclusive |= unanswered
        except _TRANSMISSION_ERRORS as e:
            # Unknown is neither clean nor a refusal: leave every
            # streak as it stands.
            self.alert(_transmission_alert(e))
            return

        # End the streaks of torrents that announced cleanly or are gone.
        for prefix in (self._COUNTER_PREFIX, self._SILENT_PREFIX):
            for counter in self._failures.names(prefix):
                name = counter.removeprefix(prefix)
                if name not in refused and name not in inconclusive:
                    self._failures.clear(counter)

        # On a run without an answer, the list still has the last refusal,
        # unless Transmission has started the torrent since.
        last_refusal = {torrent.name: torrent.message for torrent in showing_refusal}
        for name in sorted(refused.keys() | inconclusive):
            counter, silent = self._COUNTER_PREFIX + name, self._SILENT_PREFIX + name
            if name in refused:
                self._failures.increment(counter)
                self._failures.clear(silent)
            elif self._failures.count(counter):
                self._failures.increment(silent)
                if self._failures.at_threshold(silent):
                    self._failures.clear(counter)
                    self._failures.clear(silent)
            if self._failures.at_threshold(counter):
                reason = refused.get(name, last_refusal.get(name, 'refused'))
                runs = f'{self._failures.count(counter)} consecutive runs'
                if name not in refused:
                    runs += ', then no answer'
                self.alert(f'TRACKER:{name}: {self._one_line(reason)} ({runs})')


########
# MAIN #
########

CHECKERS: list[type[Checker]] = [
    AlmaChecker,
    ArchChecker,
    CachyChecker,
    DebianChecker,
    FedoraChecker,
    MintChecker,
    ProxmoxChecker,
    TrackerChecker,
    UbuntuChecker,
]


def _short_name(cls: type[Checker]) -> str:
    """'MintChecker' -> 'mint': the short command-line selector for a
    checker (the full class name is accepted as well)."""
    return cls.__name__.removesuffix('Checker').lower()


def _resolve_checker(name: str | None) -> type[Checker] | None:
    """Map a command-line selector to its checker class.

    None (no argument given) means the full suite. Otherwise name is
    matched case-insensitively against the CHECKERS entries, accepting
    either the full class name (MintChecker) or the short name (mint).
    CHECKERS is the single source of truth, so a checker added there
    becomes selectable without touching this. An unknown name raises
    ValueError listing the valid selectors.
    """
    if name is None:
        return None
    wanted = name.lower()
    for cls in CHECKERS:
        if wanted in (cls.__name__.lower(), _short_name(cls)):
            return cls
    valid = ', '.join(_short_name(cls) for cls in CHECKERS)
    raise ValueError(f"unknown checker '{name}' (choose from: {valid})")


def _checkers_epilogue() -> str:
    """The --help 'available checkers' list. Generated from CHECKERS and
    each class docstring's first line so it can't drift from reality."""
    lines = ['available checkers:']
    for cls in CHECKERS:
        doc_lines = (cls.__doc__ or '').strip().splitlines()
        first = doc_lines[0] if doc_lines else _short_name(cls)
        lines.append(f'  {_short_name(cls):<8} {first}')
    return '\n'.join(lines)


def _latest_commit() -> str:
    """Return the ID of the latest commit on GitHub's main branch."""
    request = urllib.request.Request(
        # Makes the reply the bare ID instead of a JSON description.
        UPDATE_COMMIT_URL, headers={'Accept': 'application/vnd.github.sha'})
    with urllib.request.urlopen(request, timeout=30) as response:
        commit = response.read(100).decode('ascii', errors='replace')
    # It becomes part of a URL. This also catches a reply that was cut off.
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError("GitHub's reply has no commit ID for main")
    return commit


def update_self() -> int:
    """Validate and atomically replace this script with GitHub's main copy."""
    temporary: Path | None = None
    try:
        target = Path(__file__).resolve(strict=True)
        mode = stat.S_IMODE(target.stat().st_mode)
        url = UPDATE_URL.format(commit=_latest_commit())
        print(f'new-torrents.py: downloading update from {url}')
        with urllib.request.urlopen(url, timeout=30) as response:
            source = response.read(MAX_UPDATE_BYTES + 1)
            if len(source) > MAX_UPDATE_BYTES:
                raise ValueError('download exceeds the 2 MiB size limit')
            # Require the header rather than checking it only when present.
            # TLS already guards the bytes it delivers; what it doesn't
            # catch here is a connection that closes early, since
            # read(amt) returns a short body without raising
            # IncompleteRead. Without a length to compare, a cut that
            # lands between top-level statements (say, dropping only the
            # trailing `if __name__ == '__main__':` block) still parses
            # and still defines every entry point checked below. That
            # copy would install cleanly and then exit 0 on every cron
            # run without checking anything. GitHub's raw endpoint sends
            # Content-Length for this file, so a response without one is
            # refused instead of installed unverified.
            length = response.headers.get('Content-Length', '').strip()
            if not re.fullmatch(r'[0-9]+', length):
                raise ValueError('download has no valid Content-Length; '
                                 'cannot verify it is complete')
            if len(source) != int(length):
                raise ValueError('incomplete download (Content-Length mismatch)')
        tree = ast.parse(source, filename=str(target))
        compile(tree, str(target), 'exec')
        functions = {node.name for node in tree.body
                     if isinstance(node, ast.FunctionDef)}
        classes = {node.name for node in tree.body
                   if isinstance(node, ast.ClassDef)}
        if not ({'main', '_parse_args', '_run'} <= functions and 'Checker' in classes):
            raise ValueError('download is not a new-torrents.py script')
        if source == target.read_bytes():
            print('new-torrents.py: already up to date')
            return 0
        # Keep the temporary file beside the resolved target so replacement
        # stays atomic and a symlink used to launch the checker survives.
        # Validate without executing the downloaded code; the new version
        # takes effect only on the next invocation, never midway through
        # this process's already-loaded classes and constants.
        with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=f'.{target.name}.',
                suffix='.tmp', delete=False) as output:
            temporary = Path(output.name)
            output.write(source)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        os.replace(temporary, target)
        temporary = None
        print(f'new-torrents.py: updated {target}; use the new version on your next run')
        return 0
    except (OSError, urllib.error.URLError, http.client.HTTPException,
            SyntaxError, ValueError) as e:
        print(f'new-torrents.py: update failed: {e}', file=sys.stderr)
        return 1
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as e:
                print(f'new-torrents.py: could not remove temporary update '
                      f'{temporary}: {e}', file=sys.stderr)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse and validate the command line.

    Returns a namespace with .checker_cls (None for the full suite) and
    .verbose and .update. Raises ValueError for an unknown checker name;
    argparse itself raises SystemExit(2) on other usage errors and
    SystemExit(0) after printing help for --help.
    """
    parser = argparse.ArgumentParser(
        prog='new-torrents.py',
        description=(
            'Check for new ISO torrents to mirror on mirror.tsue.net.\n'
            'Queries transmission-remote --json --list once per run. If a\n'
            'tracker refused a torrent, has Transmission announce it again and\n'
            'waits for the answer.\n'
            '\n'
            'Alerts print to stdout, one per line; any alert makes the run\n'
            'exit non-zero so healthchecks.io fires. Each alert repeats\n'
            'every run until the condition clears. A run that takes over\n'
            f'{RUN_LIMIT // 60} minutes is stopped, and prints where it was stuck instead.\n'
            'Forms:\n'
            '  NEW:<target>    upstream offers it, but no local copy exists yet\n'
            '  ORPHAN:<target> on disk, but transmission has no record of it\n'
            '  STALE:<target>  no longer offered upstream (superseded or removed)\n'
            '  EOL:<line>      local ISOs exist for a release line past EOL\n'
            '  DROPPED:<line>  local ISOs exist for a version no longer offered\n'
            '  MISSING:<glob>  no ISOs of that distro found on disk at all\n'
            '  MALFORMED:<src> upstream page or listing (or Transmission\'s error\n'
            '                  fields) returned no usable data\n'
            '  ERROR:<source>  a Transmission request failed, or local state\n'
            '                  could not be saved (details follow)\n'
            '  UNSAFE:<name>   upstream-supplied name would escape the download dir\n'
            '  EXCEPTION:<cls> a checker crashed unexpectedly (details follow)\n'
            '  DOWN:<domain>   fetches from that upstream domain keep failing; the\n'
            '                  reason and consecutive-failure count follow\n'
            '  DOWN:Ubuntu-EOL (ubuntu.com)\n'
            '                  the support-schedule fetch failed or was served\n'
            '                  from an expired cache, and the cached schedule\n'
            '                  is missing, 72h+ old, or future-dated; can fire\n'
            '                  on the first failure (reason and count follow)\n'
            '  TRACKER:<name>  the torrent\'s tracker keeps refusing it (e.g. "not\n'
            '                  authorized"); the reason and consecutive-run\n'
            '                  count follow. Runs that got no answer never\n'
            '                  count, nor do HTTP 5xx, 429 and 408 answers,\n'
            f'                  and {FAIL_THRESHOLD} of those in a row end the alert\n'
            '  <domain>        that upstream domain returned an empty or error\n'
            '                  response'
        ),
        epilog=_checkers_epilogue(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        'checker',
        nargs='?',
        metavar='CHECKER',
        help='run only this checker (e.g. mint); default: run all of them',
    )
    parser.add_argument(
        '-u', '--update',
        action='store_true',
        help='replace this script with the latest version from GitHub main '
             'and exit; use on its own',
    )
    parser.add_argument(
        '--verbose',
        action='store_true',
        help='show the live per-checker status display (default: on when '
             'stderr is a terminal, off under cron)',
    )
    args = parser.parse_args(argv)
    if args.update and len(argv) != 1:
        parser.error('-u/--update must be used on its own')
    args.checker_cls = _resolve_checker(args.checker)
    return args


def _run(args: argparse.Namespace) -> int:
    """The actual check logic. Split out from main() so main() can focus
    purely on argument parsing and the lockfile, and so this can be
    called only once the lock is safely held."""
    # Bail early if the download directory is missing
    if not ISO_DIR.is_dir():
        print(f'ERROR: transmission download directory {ISO_DIR} is missing. Exiting.')
        return 1

    checkers = [args.checker_cls] if args.checker_cls is not None else CHECKERS
    # Only Debian uses rsync. An unrelated --help/Arch/Mint invocation
    # should not need an otherwise unused external program installed.
    needs_rsync = any(issubclass(cls, DebianChecker) for cls in checkers)
    if needs_rsync and shutil.which('rsync') is None:
        print('ERROR: Please install rsync to proceed. Exiting.')
        return 1

    # A missing/failed inventory must not look like an empty daemon and flood
    # the report with false NEW/ORPHAN alerts. Query once under the checker
    # lock and validate the whole response before starting any comparisons.
    try:
        inventory = _load_transmission_inventory()
    except _TRANSMISSION_ERRORS as e:
        print(_transmission_alert(e))
        return 1

    # Run the selected checker(s) concurrently. Show the live status
    # display when running interactively or when --verbose is passed;
    # cron gets quiet output.
    interactive = sys.stderr.isatty() or args.verbose
    names = [cls.__name__ for cls in checkers]
    display = StatusDisplay(names) if interactive else None
    all_updates: set[str] = set()
    try:
        failures = FailureTracker(FAIL_FILE, FAIL_THRESHOLD)
        instances = [
            cls(ISO_DIR, inventory.names, failures, display,
                torrent_states=inventory.states)
            for cls in checkers
        ]
        with ThreadPoolExecutor(max_workers=len(instances)) as pool:
            for future in as_completed(pool.submit(checker.run) for checker in instances):
                all_updates |= future.result()

        # Persistence failure is itself an alert, not a reason to discard
        # every already-completed result (which is posted to monitoring on
        # stdout). The next run must also know saving the counters failed.
        try:
            failures.save()
        except OSError as e:
            all_updates.add(f'ERROR:failure-state: {Checker._describe_fetch_error(e)}')
    finally:
        if display:
            display.close()

    # Report all accumulated alerts and exit non-zero so healthchecks.io fires
    if all_updates:
        if display:
            display.write()  # blank line separating the status board from the alerts
        print('\n'.join(sorted(all_updates)))
        return 1

    # All checks passed
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, acquire the lockfile, then run the actual checks.

    argv defaults to sys.argv[1:] when omitted; tests pass it explicitly
    so they never inherit the test runner's own arguments. Arguments are
    parsed before the lock is touched: --help, --update, and usage errors
    (e.g. an unknown checker name) shouldn't need -- or create -- a lockfile.

    A held lock means either a legitimate overlap (a manual run colliding
    with cron) or a prior invocation stuck far longer than it should be --
    either way worth surfacing rather than silently no-op'ing, since a
    silent 0 here would mean healthchecks.io never fires and a genuinely
    stuck run could go unnoticed indefinitely. flock() ties the lock to
    this process's open file descriptor rather than the lock file's
    on-disk content, so it can't go stale across a crash, kill -9, or
    reboot the way a hand-rolled PID file could.

    A run that takes longer than RUN_LIMIT is stopped. What it had found
    is lost, but the exit is still non-zero, and stdout, which the cron
    wrapper posts, says where each thread was stuck. This has to be
    faulthandler, whose timer is a thread in C: a regular expression that
    takes hours never lets Python run a timer or a signal handler.
    """
    try:
        args = _parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as e:
        print(f'ERROR: {e}. Exiting.', file=sys.stderr)
        return 2

    if args.update:
        return update_self()

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Opening with 'w' would erase the current holder's diagnostic PID
    # before flock can refuse an overlapping run. Create without truncating
    # and rewrite the contents only after this process owns the lock.
    lock_fd = open(LOCK_FILE, 'a')
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fd.close()
        print(f'ERROR: another instance is already running (lock held on {LOCK_FILE}). Exiting.')
        return 1

    lock_fd.seek(0)
    lock_fd.truncate()
    lock_fd.write(str(os.getpid()))
    lock_fd.flush()
    faulthandler.dump_traceback_later(RUN_LIMIT, exit=True, file=sys.__stdout__)
    try:
        return _run(args)
    finally:
        faulthandler.cancel_dump_traceback_later()
        lock_fd.close()


if __name__ == '__main__':
    sys.exit(main())
