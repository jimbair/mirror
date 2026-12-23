#!/usr/bin/env python3
"""Tests for new-torrents.py

Run from the repo root:
    python3 tests/test_new_torrents.py

Or with verbose output:
    python3 tests/test_new_torrents.py -v

No external dependencies required. The script under test is imported directly;
adjust SCRIPT_PATH below if you rename or move files.
"""

import ast
import fcntl
import functools
import gzip
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tracemalloc
import unittest
import urllib.error
import zlib
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

# Import the script as a module. Since new-torrents.py has a hyphen in its
# name, importlib is required rather than a plain import statement.
SCRIPT_PATH = Path(__file__).parent.parent / 'new-torrents.py'

spec = importlib.util.spec_from_file_location('new_torrents', SCRIPT_PATH)
nt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nt)


###################
# Shared fixtures #
###################

# Padding used to satisfy body_ok()'s 250-byte minimum without polluting
# page content.  Appended to every fake page that carries real test data.
_PAD = ' ' * 300


def make_checker(cls, iso_dir, known_torrents=(), failures=None, display=None,
                 torrent_states=()):
    """Construct a checker with a real FailureTracker backed by a temp file."""
    if failures is None:
        fd = tempfile.NamedTemporaryFile(suffix='.json', delete=False)
        fd.close()
        Path(fd.name).write_text('{}')
        failures = nt.FailureTracker(Path(fd.name), 3)
        # Only __init__ ever reads this file (unit tests exercise save()
        # through their own paths), so reclaim it immediately rather than
        # leaking one stray JSON per make_checker() call. If a future
        # test ever calls save(), it recreates the file from scratch.
        Path(fd.name).unlink()
    # Older fixtures join whitespace-free machine filenames for brevity.
    # Iterable fixtures represent full names, including embedded whitespace.
    if isinstance(known_torrents, str):
        known_torrents = known_torrents.split()
    checker = cls(iso_dir, frozenset(known_torrents), failures, display,
                  torrent_states=torrent_states)
    # Both support caches default to the host's ~/.config/new-torrents/.
    # Redirect them here so a test that forgets can never read or
    # overwrite real state (Ubuntu's mtime also drives its DOWN alerts).
    if isinstance(checker, nt.MintChecker):
        checker._supported_cache_path = iso_dir / 'mint-supported.json'
    if isinstance(checker, nt.UbuntuChecker):
        checker._eol_cache_path = iso_dir / 'ubuntu-eol.json'
    return checker


def fake_fetch_fn(checker, page):
    """Return a fetch() replacement that sets checker._page and returns True.

    The page is padded to exceed body_ok()'s 250-byte minimum so callers
    only need to include the content-relevant markup, not filler bytes.
    """
    padded = page + _PAD

    def _fetch(url, name):
        checker._page = padded
        return True

    return _fetch


def fake_fetch_seq(checker, pages):
    """Return a fetch() that cycles through a sequence of pages, each padded."""
    padded = [p + _PAD for p in pages]
    it = iter(padded)

    def _fetch(url, name):
        checker._page = next(it)
        return True

    return _fetch


def http_response(body, encoding='', charset='utf-8'):
    """A finite byte stream with real HTTP header parsing and read1()."""
    response = io.BytesIO(body)
    response.headers = Message()
    response.headers['Content-Type'] = f'text/html; charset={charset}'
    response.headers['Content-Encoding'] = encoding
    return response


def http_wire_response(body, headers):
    """Use HTTPResponse itself so tests cover HTTP message framing."""
    sock = MagicMock()
    sock.makefile.return_value = io.BytesIO(
        b'HTTP/1.1 200 OK\r\n' + headers + b'\r\n' + body)
    response = http.client.HTTPResponse(sock)
    response.begin()
    return response


def tracker_reply(when, result, succeeded=False, timed_out=False, modern=True):
    """What transmission-remote --json --torrent ID --info-trackers prints
    for one torrent with one tracker, as captured from 4.1.5: when the
    latest announce finished, and how. The reply names neither the torrent
    nor its ID. An older daemon answers in the legacy envelope with
    camelCase keys (libtransmission/api-compat.cc)."""
    host = 'bttracker.debian.org:6969'
    tracker = {
        'announce': f'http://{host}/announce', 'announce_state': 1,
        'download_count': -1, 'downloader_count': -1, 'has_announced': True,
        'has_scraped': True, 'host': host, 'id': 0,
        'is_backup': False, 'last_announce_peer_count': 0,
        'last_announce_result': result, 'last_announce_start_time': 0,
        'last_announce_succeeded': succeeded, 'last_announce_time': when,
        'last_announce_timed_out': timed_out, 'last_scrape_result': '',
        'last_scrape_start_time': 0, 'last_scrape_succeeded': True,
        'last_scrape_time': 1797949820, 'last_scrape_timed_out': False,
        'leecher_count': -1, 'next_announce_time': 1797957035,
        'next_scrape_time': 1797951620,
        'scrape': f'http://{host}/scrape', 'scrape_state': 1,
        'seeder_count': -1, 'sitename': 'debian', 'tier': 0,
    }
    if modern:
        return {'id': 12, 'jsonrpc': '2.0',
                'result': {'torrents': [{'tracker_stats': [tracker]}]}}

    def camel(key):
        return re.sub('_([a-z])', lambda match: match.group(1).upper(), key)

    return {'result': 'success', 'arguments': {'torrents': [
        {'trackerStats': [{camel(key): value for key, value in tracker.items()}]}]}}


class TestTransmissionInventory(unittest.TestCase):
    # Synthetic replies matching both envelopes negotiated by the 4.1.4 CLI.
    # --list requests object rows (no table format) and --json emits the raw
    # response: https://github.com/transmission/transmission/blob/4.1.4/utils/remote.cc
    @staticmethod
    def reply(torrents, modern=True):
        if modern:
            return {'jsonrpc': '2.0', 'id': 7, 'result': {'torrents': torrents}}
        return {'result': 'success', 'tag': 7, 'arguments': {'torrents': torrents}}

    def test_both_envelopes_preserve_exact_names_and_include_every_status(self):
        rows = [
            {'name': 'arch.iso', 'status': 0, 'error': 1},
            {'name': 'Fedora Workstation.iso', 'status': 4},
            {'name': 'image<&>é.iso', 'status': 6},
            {'name': 'literal&amp;.iso', 'comment': 'unrelated.iso'},
            {'name': ' padded name.iso '},
            {'name': 'arch.iso'},
        ]
        expected = frozenset(row['name'] for row in rows)
        for modern in (False, True):
            with self.subTest(modern=modern):
                names = nt._parse_transmission_inventory(
                    json.dumps(self.reply(rows, modern))).names
                self.assertIsInstance(names, frozenset)
                self.assertEqual(names, expected)
                self.assertNotIn('unrelated.iso', names)

    def test_empty_inventory_is_valid_in_both_envelopes(self):
        for modern in (False, True):
            with self.subTest(modern=modern):
                self.assertEqual(nt._parse_transmission_inventory(
                    json.dumps(self.reply([], modern))),
                    nt.TransmissionInventory(frozenset(), ()))

    @staticmethod
    def row(name, error=0, message='', modern=True, torrent_id=7):
        """A --list row as 4.1 sends it: the message is error_string in
        the JSON-RPC 2.0 envelope and errorString in the legacy one
        (libtransmission/api-compat.cc)."""
        return {'id': torrent_id, 'name': name, 'error': error,
                ('error_string' if modern else 'errorString'): message}

    def test_error_state_is_read_in_each_envelopes_spelling(self):
        refusal = 'Requested download is not authorized for use with this tracker.'
        for modern in (False, True):
            with self.subTest(modern=modern):
                rows = [self.row('refused.iso', 2, refusal, modern, 41),
                        self.row('missing files.iso', 3, 'No data found!', modern, 42),
                        self.row('clean.iso', 0, '', modern, 43),
                        self.row('warned.iso', 1, 'announce slower', modern, 44)]
                inventory = nt._parse_transmission_inventory(
                    json.dumps(self.reply(rows, modern)))
                self.assertEqual(inventory.names, frozenset(
                    {'refused.iso', 'missing files.iso', 'clean.iso', 'warned.iso'}))
                # One for every torrent, with its exact text, sorted.
                self.assertEqual(inventory.states, (
                    nt.TorrentState('clean.iso', 0, '', 43),
                    nt.TorrentState('missing files.iso', 3, 'No data found!', 42),
                    nt.TorrentState('refused.iso', 2, refusal, 41),
                    nt.TorrentState('warned.iso', 1, 'announce slower', 44),
                ))

    def test_unreadable_error_state_keeps_names_but_is_never_clean(self):
        """--list requests both error fields for every torrent. A row
        without them, or with values Transmission never sends, makes the
        error state unknown: reading it as "no error" would end every
        refusal streak, while rejecting the inventory would stop the
        distro checks over a field only TrackerChecker uses."""
        bad_rows = [
            {'name': 'x.iso'},
            {'name': 'x.iso', 'error': 0},
            {'name': 'x.iso', 'error_string': ''},
            {'name': 'x.iso', 'error': None, 'error_string': ''},
            {'name': 'x.iso', 'error': '2', 'error_string': 'refused'},
            {'name': 'x.iso', 'error': True, 'error_string': 'refused'},
            {'name': 'x.iso', 'error': 2.0, 'error_string': 'refused'},
            {'name': 'x.iso', 'error': -1, 'error_string': ''},
            {'name': 'x.iso', 'error': 4, 'error_string': 'a code from the future'},
            {'name': 'x.iso', 'error': 2, 'error_string': None},
            {'name': 'x.iso', 'error': 2, 'error_string': ['refused']},
        ]
        for bad in bad_rows:
            with self.subTest(row=bad):
                # With a good ID, so that only the error field is at fault.
                inventory = nt._parse_transmission_inventory(json.dumps(
                    self.reply([self.row('ok.iso', 2, 'refused'), {'id': 8, **bad}])))
                self.assertEqual(inventory.names, frozenset({'ok.iso', 'x.iso'}))
                self.assertIsNone(inventory.states)

    def test_torrent_without_a_usable_id_is_never_clean(self):
        """TrackerChecker looks a torrent up and has it announced again by
        its ID. Without one it can't tell a lasting refusal from an old one,
        or a clean torrent from one that was only just started, so the state
        is unknown rather than clean."""
        for bad_id in (None, 0, -1, True, 7.0, '7', [7], 'missing'):
            for error in ((2, 'refused'), (0, '')):
                with self.subTest(id=bad_id, error=error):
                    row = self.row('x.iso', *error, torrent_id=bad_id)
                    if bad_id == 'missing':
                        del row['id']
                    inventory = nt._parse_transmission_inventory(json.dumps(
                        self.reply([self.row('ok.iso', 2, 'refused'), row])))
                    self.assertEqual(inventory.names, frozenset({'ok.iso', 'x.iso'}))
                    self.assertIsNone(inventory.states)

    def test_invalid_json_and_rpc_envelopes_are_rejected(self):
        replies = [
            '', '{', 'null', '[]', '"text"', '{}',
            json.dumps({'result': 'permission denied', 'arguments': {'torrents': []}}),
            json.dumps({'arguments': {'torrents': []}}),
            json.dumps({'jsonrpc': '1.0', 'result': {'torrents': []}}),
            json.dumps({'jsonrpc': '2.0', 'error': {'code': -1, 'message': 'failed'}}),
            json.dumps({'jsonrpc': '2.0', 'error': None, 'result': {'torrents': []}}),
            json.dumps({'result': 'success', 'error': {'message': 'failed'},
                        'arguments': {'torrents': []}}),
        ]
        for reply in replies:
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                nt._parse_transmission_inventory(reply)

    def test_incomplete_inventory_is_rejected_instead_of_partially_used(self):
        malformed = [
            None, [], 'text', {}, {'torrents': None}, {'torrents': {}},
            {'torrents': 'arch.iso'}, {'torrents': [None]},
            {'torrents': [{'name': 'valid.iso'}, {}]},
        ]
        malformed.extend({'torrents': [{'name': name}]}
                         for name in (None, '', 42, False, [], {}))
        for modern in (False, True):
            for arguments in malformed:
                reply = ({'jsonrpc': '2.0', 'result': arguments} if modern else
                         {'result': 'success', 'arguments': arguments})
                with self.subTest(reply=reply), self.assertRaises(ValueError):
                    nt._parse_transmission_inventory(json.dumps(reply))

    def test_load_runs_one_read_only_json_query_with_a_timeout(self):
        reply = json.dumps(self.reply([self.row('arch.iso')]))
        with patch('subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, stdout=reply, stderr='')) as run:
            self.assertEqual(nt._load_transmission_inventory(), nt.TransmissionInventory(
                frozenset({'arch.iso'}), (nt.TorrentState('arch.iso', 0, '', 7),)))
        run.assert_called_once_with(
            [nt.TRANSMISSION_REMOTE, '--json', '--list'],
            capture_output=True, text=True, encoding='utf-8', errors='surrogateescape',
            timeout=nt.TRANSMISSION_TIMEOUT)

    def test_tracker_text_in_another_encoding_leaves_the_list_usable(self):
        """--list repeats what each tracker answered, and Transmission 4.1.5
        writes that into its JSON without checking it. One Latin-1 character
        must not cost the names, or no checker runs while it shows."""
        for modern in (True, False):
            for code in (1, 2):
                with self.subTest(modern=modern, code=code):
                    reply = json.dumps(self.reply([
                        self.row('image é.iso', modern=modern, torrent_id=1),
                        self.row('refused.iso', code, 'REASON', modern, 2),
                    ], modern), ensure_ascii=False).encode().replace(b'REASON', b'refus\xe9')

                    def run(command, **options):
                        # What subprocess.run() does with the program's bytes.
                        return subprocess.CompletedProcess(command, 0, stderr='', stdout=(
                            reply.decode(options['encoding'], options['errors'])))

                    with patch('subprocess.run', side_effect=run):
                        inventory = nt._load_transmission_inventory()
                    self.assertEqual(inventory, nt.TransmissionInventory(
                        frozenset({'image é.iso', 'refused.iso'}),
                        (nt.TorrentState('image é.iso', 0, '', 1),
                         nt.TorrentState('refused.iso', code, 'refus\udce9', 2))))

    def test_transmission_alert_is_one_printable_bounded_line(self):
        """An RPC error can hold such a byte too, or anything else a daemon
        or a proxy in front of it says. print() can't encode a surrogate."""
        alert = nt._transmission_alert(ValueError('refus\udce9\r\nNEW:forged \x1b[2J' + 'x' * 400))
        self.assertTrue(alert.startswith(
            'ERROR:transmission: refus\\udce9 NEW:forged \\x1b[2Jxxx'), alert)
        self.assertEqual(len(alert), len('ERROR:transmission: ') + 300)
        alert.encode('utf-8')

    def test_nonzero_exit_is_rejected_even_if_stdout_is_a_valid_inventory(self):
        reply = json.dumps(self.reply([]))
        with patch('subprocess.run', return_value=subprocess.CompletedProcess(
                [], 17, stdout=reply, stderr='Connection refused\nadditional detail')):
            with self.assertRaisesRegex(ValueError, 'exit 17: Connection refused'):
                nt._load_transmission_inventory()

    def test_rpc_error_with_exit_zero_is_rejected(self):
        for reply in ({'result': 'permission denied', 'arguments': {}},
                      {'jsonrpc': '2.0', 'error': {'message': 'permission denied'}}):
            with self.subTest(reply=reply), patch('subprocess.run', return_value=
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(reply), stderr='')):
                with self.assertRaisesRegex(ValueError, 'permission denied'):
                    nt._load_transmission_inventory()


class TestFailureTracker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / 'failures.json'

    def _tracker(self, threshold=3):
        return nt.FailureTracker(self.path, threshold)

    def test_starts_empty(self):
        t = self._tracker()
        self.assertFalse(t.at_threshold('x'))

    def test_increment_and_threshold(self):
        t = self._tracker(threshold=2)
        t.increment('svc')
        self.assertFalse(t.at_threshold('svc'))
        t.increment('svc')
        self.assertTrue(t.at_threshold('svc'))

    def test_clear_removes_counter(self):
        t = self._tracker()
        t.increment('svc')
        t.clear('svc')
        self.assertFalse(t.at_threshold('svc'))

    def test_clear_nonexistent_is_noop(self):
        t = self._tracker()
        t.clear('ghost')  # should not raise

    def test_count_reports_consecutive_failures(self):
        """count() is the tally the DOWN: alert prints, so it must track
        increment()/clear() exactly and report 0 (not raise) for a name
        it has never seen."""
        t = self._tracker()
        self.assertEqual(t.count('svc'), 0)
        t.increment('svc')
        t.increment('svc')
        self.assertEqual(t.count('svc'), 2)
        t.clear('svc')
        self.assertEqual(t.count('svc'), 0)

    def test_count_survives_reload(self):
        """The alert's "N consecutive failures" spans runs, so the count
        must come back from disk, not restart at zero."""
        t = self._tracker()
        t.increment('svc')
        t.increment('svc')
        t.save()
        self.assertEqual(self._tracker().count('svc'), 2)

    def test_save_writes_json(self):
        t = self._tracker()
        t.increment('svc')
        t.save()
        data = json.loads(self.path.read_text())
        self.assertEqual(data['svc'], 1)

    def test_save_skipped_when_clean(self):
        # A tracker that never mutates should not create the file
        path = self.tmp / 'never.json'
        t = nt.FailureTracker(path, 3)
        t.save()
        self.assertFalse(path.exists())

    def test_persists_across_instances(self):
        t1 = self._tracker(threshold=5)
        t1.increment('svc')
        t1.increment('svc')
        t1.save()

        t2 = self._tracker(threshold=5)
        self.assertFalse(t2.at_threshold('svc'))
        t2.increment('svc')
        t2.increment('svc')
        t2.increment('svc')
        self.assertTrue(t2.at_threshold('svc'))

    def test_corrupt_json_starts_fresh(self):
        self.path.write_text('not valid json')
        t = self._tracker()
        self.assertFalse(t.at_threshold('x'))  # no crash, empty state

    def test_non_utf8_state_starts_fresh(self):
        self.path.write_bytes(b'\xff')
        self.assertEqual(self._tracker().count('svc'), 0)

    def test_non_int_values_are_discarded(self):
        """A hand-edited failures.json carrying non-int values (e.g.
        {"Debian": "2"} while debugging an outage) must not poison the
        tracker: increment()/at_threshold() would otherwise raise
        TypeError inside fetch()'s except-handler, turning every fetch
        failure into a recurring EXCEPTION alert instead of a clean
        counter. Bad entries start fresh; good ones survive intact."""
        self.path.write_text(json.dumps(
            {'bad': '2', 'null': None, 'list': [1], 'flag': True, 'good': 2}))
        t = self._tracker(threshold=2)
        self.assertEqual(t._counts, {'good': 2})
        self.assertTrue(t.at_threshold('good'))
        t.increment('bad')  # must not raise
        self.assertFalse(t.at_threshold('bad'))  # counted from 0, not "21"

    def test_save_leaves_no_temp_file(self):
        """A successful save cleans up after itself: no temp file
        remains next to failures.json."""
        t = self._tracker()
        t.increment('svc')
        t.save()
        self.assertFalse((self.path.parent / (self.path.name + '.tmp')).exists())

    def test_save_replaces_atomically_in_same_directory(self):
        """save() must commit via os.replace() from a temp file in the
        target's own directory: rename(2) is atomic on POSIX, and a
        temp file on another filesystem (e.g. /tmp) would not be."""
        t = self._tracker()
        t.increment('svc')
        with patch('os.replace') as replace:
            t.save()
        replace.assert_called_once()
        tmp, target = replace.call_args[0]
        self.assertEqual(target, self.path)
        self.assertEqual(tmp.parent, self.path.parent)

    def test_crash_before_replace_preserves_previous_file(self):
        """Simulated crash between the temp write and the rename: the
        previous good file must survive intact. The old code wrote the
        main file directly, so a mid-write crash truncated it and
        _load() silently started fresh -- wiping the very outage
        counters this file exists to preserve."""
        t = self._tracker()
        t.increment('svc')
        t.save()
        t.increment('svc')
        with patch('os.replace', side_effect=OSError('simulated crash')):
            with self.assertRaises(OSError):
                t.save()
        self.assertEqual(json.loads(self.path.read_text()), {'svc': 1})
        # The stale temp from the crashed save is harmless: the next
        # successful save overwrites it and leaves no trace.
        t.save()
        self.assertEqual(json.loads(self.path.read_text()), {'svc': 2})
        self.assertFalse((self.path.parent / (self.path.name + '.tmp')).exists())

    def test_names_returns_a_snapshot_of_one_prefix(self):
        t = self._tracker()
        for name in ('Tracker:a.iso', 'Tracker:b c.iso', 'Fedora', 'Trackerless'):
            t.increment(name)
        names = t.names('Tracker:')
        self.assertEqual(sorted(names), ['Tracker:a.iso', 'Tracker:b c.iso'])
        for name in names:  # clearing what it listed must not disturb the listing
            t.clear(name)
        self.assertEqual(t.names('Tracker:'), [])
        self.assertEqual(sorted(t.names('')), ['Fedora', 'Trackerless'])

    def test_names_is_safe_while_other_threads_add_and_clear_counters(self):
        """TrackerChecker lists its counters while the distro checkers
        update theirs. With the lock removed, this test fails on
        "dictionary changed size during iteration"."""
        t = self._tracker()
        for i in range(2000):
            t.increment(f'Tracker:{i}.iso')
        stop = threading.Event()
        errors = []

        def churn():
            i = 0
            while not stop.is_set():
                t.increment(f'Linux-Mint-{i}')
                t.clear(f'Linux-Mint-{i}')
                i += 1

        def list_counters():
            try:
                for _ in range(300):
                    self.assertEqual(len(t.names('Tracker:')), 2000)
            except Exception as e:  # reported on the main thread below
                errors.append(e)
            finally:
                stop.set()

        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)  # switch threads as often as possible
        try:
            threads = [threading.Thread(target=churn),
                       threading.Thread(target=list_counters)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        finally:
            sys.setswitchinterval(interval)
            stop.set()
        self.assertEqual(errors, [])
        self.assertFalse(any(thread.is_alive() for thread in threads))


class _FakeTTY(io.StringIO):
    """A StringIO that also has a working fileno(). Plain StringIO's
    fileno() raises io.UnsupportedOperation, which is itself an OSError
    subclass -- _redraw()'s `except OSError` swallows it and silently
    falls back to width 80 before os.get_terminal_size() is ever reached,
    which would mask any os.get_terminal_size mock in these tests
    regardless of what it's set to return."""

    def fileno(self) -> int:
        return 2  # stderr's real fd; StatusDisplay always writes to
        # sys.stderr, never sys.stdout. os.get_terminal_size is itself
        # mocked in every test that uses this, so the actual value
        # returned here is never used for anything -- but it should
        # still say what it claims to stand in for.


class _BrokenStderr(_FakeTTY):
    """A stderr whose reader goes away after a number of writes."""

    def __init__(self, writes) -> None:
        super().__init__()
        self.writes_left = writes

    def write(self, text: str) -> int:
        if not self.writes_left:
            raise BrokenPipeError(32, 'Broken pipe')
        self.writes_left -= 1
        return super().write(text)


class TestStatusDisplay(unittest.TestCase):
    """StatusDisplay writes ANSI cursor-control codes to stderr; these tests
    capture that output rather than parsing it visually."""

    def _display(self, names=('CheckerA',), term_width=80):
        # _redraw() now re-measures the terminal on every call (to catch a
        # mid-run resize), so simulating a width means patching
        # os.get_terminal_size for the test's whole lifetime, not just
        # poking _term_width once after construction.
        fake_size = type('R', (), {'columns': term_width})()
        size_patcher = patch('os.get_terminal_size', return_value=fake_size)
        size_patcher.start()
        self.addCleanup(size_patcher.stop)

        with patch('sys.stderr', _FakeTTY()):
            d = nt.StatusDisplay(list(names))

        def _cleanup():
            with patch('sys.stderr', _FakeTTY()):
                d.close()
        self.addCleanup(_cleanup)
        return d

    def test_initial_row_counts_are_one_line_each(self):
        d = self._display(names=('CheckerA', 'CheckerB'))
        self.assertEqual(d._last_rows, [1, 1])

    def test_last_rows_updates_after_redraw(self):
        d = self._display(names=('CheckerA',))
        with patch('sys.stderr', _FakeTTY()):
            d.start('CheckerA')
        self.assertEqual(d._last_rows, [1])

    def test_cursor_moves_by_previous_not_new_row_count(self):
        """The core of the fix: when a line's wrapped height changes between
        redraws, the next redraw must move the cursor by how many rows are
        actually on screen from the PREVIOUS render, not by the row count
        of the content about to be printed — otherwise the live display
        drifts out of alignment with what's really there."""
        d = self._display(names=('CheckerA',), term_width=50)
        with patch('sys.stderr', _FakeTTY()):
            d.update('CheckerA', 'x' * 40)  # wraps to 2 rows at width 50
        self.assertEqual(d._last_rows, [2])

        buf = _FakeTTY()
        with patch('sys.stderr', buf):
            d.update('CheckerA', 'short')  # fits in 1 row
        cursor_up_amounts = [int(n) for n in re.findall(r'\x1b\[(\d+)A', buf.getvalue())]
        self.assertIn(
            2, cursor_up_amounts,
            f'Expected a cursor move by the old row count (2), got: {cursor_up_amounts}',
        )
        self.assertEqual(d._last_rows, [1])

    def test_term_width_refreshed_on_resize_mid_run(self):
        """A terminal resize between two redraws must be picked up by the
        next one, not left using the width measured at __init__. The
        rendered line (name prefix + status, 63 visible chars for this
        status text) wraps differently depending on which width is
        actually in effect: 1 row at 80 columns, 2 rows at 40."""
        d = self._display(names=('CheckerA',), term_width=80)
        with patch('sys.stderr', _FakeTTY()):
            d.update('CheckerA', 'x' * 40)
        self.assertEqual(d._term_width, 80)
        self.assertEqual(d._last_rows, [1])

        # Simulate the user narrowing their terminal mid-run.
        narrower = type('R', (), {'columns': 40})()
        with patch('os.get_terminal_size', return_value=narrower):
            with patch('sys.stderr', _FakeTTY()):
                d.update('CheckerA', 'x' * 40)
        self.assertEqual(
            d._term_width, 40,
            'Expected _redraw() to re-measure and pick up the new width',
        )
        self.assertEqual(
            d._last_rows, [2],
            'The same rendered line should now be computed as wrapping '
            'to 2 rows at the new, narrower width',
        )

    def test_close_leaves_final_state_visible(self):
        d = self._display(names=('CheckerA',))
        with patch('sys.stderr', _FakeTTY()):
            d.finish('CheckerA', 0)
        buf = _FakeTTY()
        with patch('sys.stderr', buf):
            d.close()
        self.assertIn('CheckerA', buf.getvalue())

    def test_a_failed_write_ends_the_display_and_nothing_else(self):
        """Whichever write is the first to fail. The next ones go nowhere
        instead of raising again."""
        def show():
            d = nt.StatusDisplay(['CheckerA', 'CheckerB'])
            try:
                d.start('CheckerA')
                d.update('CheckerA', 'fetching')
                d.finish('CheckerA', 1)
                d.error('CheckerB')
            finally:
                d.close()
            d.write()

        # Keep the refresh thread out of it, so that the count is exact.
        with patch.object(nt.StatusDisplay, '_refresh_loop'):
            working = _BrokenStderr(writes=10_000)
            with patch('sys.stderr', working):
                show()
                self.assertIs(sys.stderr, working)
            needed = 10_000 - working.writes_left
            self.assertGreater(needed, 20)
            for writes in range(needed):
                broken = _BrokenStderr(writes)
                with self.subTest(writes=writes), patch('sys.stderr', broken):
                    show()
                    self.assertIsNot(sys.stderr, broken)
                    self.addCleanup(sys.stderr.close)

    def test_error_marks_done_and_errored(self):
        """error() is distinct from finish(): it's for a checker crashing,
        not for a normal completion (with or without alerts)."""
        d = self._display(names=('CheckerA',))
        with patch('sys.stderr', _FakeTTY()):
            d.error('CheckerA')
        self.assertTrue(d._done['CheckerA'])
        self.assertTrue(d._errored.get('CheckerA'))

    def test_error_uses_red_not_green_or_cyan(self):
        """The RED color was previously reserved but unused; error() should
        actually render with it, not fall through to the finish() colors."""
        d = self._display(names=('CheckerA',))
        with patch('sys.stderr', _FakeTTY()):
            d.error('CheckerA')
        rendered = d._render_line('CheckerA')
        self.assertIn(nt.StatusDisplay._RED, rendered)
        self.assertNotIn(nt.StatusDisplay._GREEN, rendered)
        self.assertNotIn(nt.StatusDisplay._CYAN, rendered)


class TestCheckerBase(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ftrack = nt.FailureTracker(self.tmp / 'f.json', 3)

    def _checker(self, status=''):
        # Use AlmaChecker as a concrete stand-in for the abstract base
        return make_checker(nt.AlmaChecker, self.tmp, known_torrents=status,
                            failures=self.ftrack)

    @staticmethod
    def _content_encoding(value):
        """A headers.get() side_effect scoped to the one real call fetch()
        makes (headers.get('Content-Encoding', '')), falling back to the
        caller's own default for any other header. A blanket
        `.return_value = value` would return that same value for ANY
        header lookup, silently masking a future refactor that reads a
        different header through the same mock."""
        return lambda key, default='': value if key == 'Content-Encoding' else default

    def test_check_iso_in_status_no_alert(self):
        """ISO already known to transmission → no alert."""
        c = self._checker(status='archlinux-2025.01.01-x86_64.iso')
        c.check_iso('archlinux-2025.01.01-x86_64.iso')
        self.assertEqual(c.updates, set())

    def test_check_iso_missing_alerts_new(self):
        """ISO not on disk and not in transmission → NEW: alert."""
        c = self._checker()
        c.check_iso('archlinux-2025.01.01-x86_64.iso')
        self.assertIn('NEW:archlinux-2025.01.01-x86_64.iso', c.updates)

    def test_check_iso_missing_custom_alert(self):
        """check_iso respects a custom alert name."""
        c = self._checker()
        c.check_iso('archlinux-2025.01.01-x86_64.iso', 'NEW:Arch-2025.01.01')
        self.assertIn('NEW:Arch-2025.01.01', c.updates)
        self.assertNotIn('NEW:archlinux-2025.01.01-x86_64.iso', c.updates)

    def test_check_iso_orphan_on_disk_not_in_status(self):
        """ISO present on disk but not in transmission → ORPHAN: alert."""
        iso = self.tmp / 'archlinux-2025.01.01-x86_64.iso'
        iso.write_bytes(b'x' * 100)
        c = self._checker()
        c.check_iso('archlinux-2025.01.01-x86_64.iso')
        self.assertIn('ORPHAN:archlinux-2025.01.01-x86_64.iso', c.updates)

    def test_check_iso_zero_byte_file_treated_as_missing(self):
        """A zero-byte ISO on disk is treated as absent, not an orphan."""
        iso = self.tmp / 'archlinux-2025.01.01-x86_64.iso'
        iso.write_bytes(b'')
        c = self._checker()
        c.check_iso('archlinux-2025.01.01-x86_64.iso')
        self.assertIn('NEW:archlinux-2025.01.01-x86_64.iso', c.updates)
        self.assertNotIn('ORPHAN:archlinux-2025.01.01-x86_64.iso', c.updates)

    def test_check_iso_disappearing_during_a_disk_check_is_missing(self):
        c = self._checker()
        path = MagicMock()
        path.exists.return_value = True
        path.stat.side_effect = FileNotFoundError(2, 'removed concurrently')
        with patch.object(c, '_safe_path', return_value=path):
            c.check_iso('archlinux-2025.01.01-x86_64.iso')
        self.assertEqual(c.updates, {'NEW:archlinux-2025.01.01-x86_64.iso'})

    def test_check_iso_keeps_permission_errors_visible(self):
        c = self._checker()
        path = MagicMock()
        path.stat.side_effect = PermissionError(13, 'not readable')
        with patch.object(c, '_safe_path', return_value=path), \
             self.assertRaises(PermissionError):
            c.check_iso('archlinux-2025.01.01-x86_64.iso')

    def test_check_dir_in_status_no_alert(self):
        d = self.tmp / 'Fedora-Workstation-42'
        d.mkdir()
        c = self._checker(status='Fedora-Workstation-42')
        c.check_dir('Fedora-Workstation-42')
        self.assertEqual(c.updates, set())

    def test_check_dir_missing_alerts_new(self):
        c = self._checker()
        c.check_dir('Fedora-Workstation-42')
        self.assertIn('NEW:Fedora-Workstation-42', c.updates)

    def test_check_dir_orphan_on_disk_not_in_status(self):
        d = self.tmp / 'Fedora-Workstation-42'
        d.mkdir()
        c = self._checker()
        c.check_dir('Fedora-Workstation-42')
        self.assertIn('ORPHAN:Fedora-Workstation-42', c.updates)

    def test_check_dir_prefix_of_unrelated_entry_not_treated_as_known(self):
        """A raw substring test on known_torrents would treat
        'Fedora-Workstation-Live-x86_64-42' as already known if only the
        unrelated, longer 'Fedora-Workstation-Live-x86_64-420' (a
        different Fedora major) were actually present -- directory names
        have no trailing extension to act as a natural boundary the way
        *.iso filenames do, so a version number that's an exact numeric
        prefix of another silently masks a genuinely missing release.
        Requires a whole-name match instead of a plain substring test."""
        c = self._checker(status='Fedora-Workstation-Live-x86_64-420')
        c.check_dir('Fedora-Workstation-Live-x86_64-42')
        self.assertIn('NEW:Fedora-Workstation-Live-x86_64-42', c.updates)

    def test_known_names_with_spaces_and_html_characters_match_exactly(self):
        names = ('Fedora Workstation<&>é.iso', 'Fedora Workstation directory')
        c = self._checker(status=names)
        c.check_iso(names[0])
        c.check_dir(names[1])
        self.assertEqual(c.updates, set())

    def test_name_inside_an_unrelated_torrent_is_not_known(self):
        c = self._checker(status=('other arch.iso files',))
        c.check_iso('arch.iso')
        self.assertEqual(c.updates, {'NEW:arch.iso'})

    def test_check_iso_blocks_relative_path_traversal(self):
        """A scraped name is never opened or read, only checked for
        existence/size -- but a crafted '../'-laden name could otherwise
        be used to probe for the existence of arbitrary files on the host,
        entirely outside iso_dir. Must alert UNSAFE, not ORPHAN/NEW."""
        c = self._checker()
        c.check_iso('../../../../../../etc/passwd')
        self.assertEqual(c.updates, {'UNSAFE:../../../../../../etc/passwd'})

    def test_check_iso_blocks_absolute_path_injection(self):
        """Path's own '/' operator replaces the left side entirely when
        the right side is absolute, so a name like '/etc/passwd' escapes
        iso_dir just as effectively as a relative traversal -- and more
        directly, since it needs no '../' at all."""
        c = self._checker()
        c.check_iso('/etc/passwd')
        self.assertEqual(c.updates, {'UNSAFE:/etc/passwd'})

    def test_check_dir_blocks_path_traversal(self):
        """Same protection applies to check_dir(), used by the Fedora and
        AlmaLinux checkers."""
        c = self._checker()
        c.check_dir('../../../../etc')
        self.assertEqual(c.updates, {'UNSAFE:../../../../etc'})

    def test_traversal_that_ends_up_back_inside_is_still_unsafe(self):
        """'..' is no part of a legitimate name, wherever it leads."""
        c = self._checker()
        for name in ('Fedora/../arch.iso', 'arch.iso/..', '..'):
            c.updates.clear()
            c.check_iso(name)
            c.check_dir(name)
            self.assertEqual(c.updates, {f'UNSAFE:{name}'})

    def test_check_iso_normal_names_unaffected_by_safety_check(self):
        """The safety check must not false-positive on any legitimate,
        ordinary filename."""
        c = self._checker()
        for name in ('archlinux-2025.06.01-x86_64.iso', 'odd..name.iso', '...iso'):
            c.updates.clear()
            c.check_iso(name)
            self.assertEqual(c.updates, {f'NEW:{name}'})

    def test_local_symlinks_are_not_blamed_on_upstream(self):
        """UNSAFE is about a name from an upstream page. A link in the
        download directory is the maintainer's, whether it leads to another
        disk, nowhere, or to itself (a RuntimeError on Python 3.11 and 3.12
        when it was resolved, which ended the checker)."""
        elsewhere = self.tmp / 'another disk'
        (elsewhere / 'directory').mkdir(parents=True)
        (elsewhere / 'moved.iso').write_bytes(b'x')
        iso_dir = self.tmp / 'Downloads'
        iso_dir.mkdir()
        c = make_checker(nt.AlmaChecker, iso_dir, failures=self.ftrack)
        for name, target, check, alert in (
                ('moved.iso', elsewhere / 'moved.iso', c.check_iso, 'ORPHAN'),
                ('directory', elsewhere / 'directory', c.check_dir, 'ORPHAN'),
                ('dangling.iso', elsewhere / 'gone.iso', c.check_iso, 'NEW'),
                ('loop.iso', 'loop.iso', c.check_iso, 'NEW'),
                ('loop', 'loop', c.check_dir, 'NEW')):
            with self.subTest(name=name):
                (iso_dir / name).symlink_to(target)
                c.updates.clear()
                check(name)
                self.assertEqual(c.updates, {f'{alert}:{name}'})

    def test_upstream_text_cannot_forge_alerts_or_reach_the_terminal(self):
        """Alerts are one per line, and all of them go through alert():
        names from a page, a server's own HTTP reason, and what a crash
        says about either."""
        display = MagicMock()
        c = make_checker(nt.AlmaChecker, self.tmp, failures=self.ftrack, display=display)
        self._prime_failures('svc', 2)
        err = urllib.error.HTTPError('https://example.com/x', 503, 'Down\x1b[2J', {},
                                     io.BytesIO(b''))
        self.addCleanup(err.close)

        def check():
            c.check_dir('Fedora-A\nDROPPED:Fedora-43')
            c.check_iso('\x1b[31mred \udce9.iso')
            with patch('urllib.request.urlopen', side_effect=err):
                c.fetch('https://example.com/x', 'svc')
            raise ValueError('x\nNEW:forged\x1b[2J')

        c.check = check
        self.assertEqual(c.run(), {
            'NEW:Fedora-A\\nDROPPED:Fedora-43',
            'NEW:\\x1b[31mred \\udce9.iso',
            'DOWN:example.com: HTTP 503 Down\\x1b[2J (3 consecutive failures)',
            'EXCEPTION:AlmaChecker: ValueError: x NEW:forged\\x1b[2J',
        })
        shown = [call.args[1] for call in display.update.call_args_list]
        self.assertTrue(any('Fedora-A' in text for text in shown))
        for text in (*c.updates, *shown):
            self.assertTrue(text.isprintable(), text)

    def test_fetch_failure_increments_counter(self):
        c = self._checker()
        with patch('urllib.request.urlopen',
                   side_effect=urllib.error.URLError('connection refused')):
            c.fetch('https://example.com/x', 'example')
        self.assertEqual(self.ftrack._counts.get('example', 0), 1)

    def test_fetch_success_clears_counter(self):
        self.ftrack.increment('example')
        self.ftrack.increment('example')
        c = self._checker()
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read1.side_effect = io.BytesIO(b'hello world' * 50).read1
        mock_resp.headers.get_content_charset.return_value = 'utf-8'
        mock_resp.headers.get.side_effect = self._content_encoding('')
        with patch('urllib.request.urlopen', return_value=mock_resp):
            c.fetch('https://example.com/x', 'example')
        self.assertEqual(self.ftrack._counts.get('example', 0), 0)

    def test_fetch_no_alert_below_threshold(self):
        c = self._checker()
        err = urllib.error.URLError('down')
        with patch('urllib.request.urlopen', side_effect=err):
            c.fetch('https://example.com/x', 'svc')
            c.fetch('https://example.com/x', 'svc')
        # Two failures, threshold is 3 — should not alert yet
        self.assertEqual(c.updates, set())

    def test_fetch_alerts_at_threshold(self):
        """At the threshold the alert is DOWN:<domain> plus the reason and
        the consecutive-failure count -- not the bare domain, which used
        to discard why the fetch failed. URLError('down') has a plain-str
        .reason, so the URLError itself is what gets described."""
        c = self._checker()
        err = urllib.error.URLError('down')
        with patch('urllib.request.urlopen', side_effect=err):
            c.fetch('https://example.com/x', 'svc')
            c.fetch('https://example.com/x', 'svc')
            c.fetch('https://example.com/x', 'svc')
        self.assertEqual(
            c.updates,
            {'DOWN:example.com: URLError: <urlopen error down> '
             '(3 consecutive failures)'},
        )

    def _prime_failures(self, name, n):
        """Persisted state of n earlier consecutive failures, so the next
        failed fetch is number n + 1."""
        for _ in range(n):
            self.ftrack.increment(name)

    def test_fetch_alert_names_domain_not_counter_name(self):
        """The alert is keyed on the URL's domain; the counter name ('svc'
        here, a distro name in real use) is bookkeeping only and must not
        leak into the alert."""
        self._prime_failures('svc', 2)
        c = self._checker()
        with patch('urllib.request.urlopen',
                   side_effect=ConnectionRefusedError(111, 'Connection refused')):
            c.fetch('https://mirror.example.org/path/x', 'svc')
        (alert,) = c.updates
        self.assertTrue(alert.startswith('DOWN:mirror.example.org: '), alert)
        self.assertNotIn('svc', alert)

    def test_fetch_alert_reports_dns_failure(self):
        self._prime_failures('svc', 2)
        c = self._checker()
        err = urllib.error.URLError(
            socket.gaierror(-2, 'Name or service not known'))
        with patch('urllib.request.urlopen', side_effect=err):
            c.fetch('https://example.com/x', 'svc')
        self.assertEqual(
            c.updates,
            {'DOWN:example.com: gaierror: [Errno -2] Name or service not '
             'known (3 consecutive failures)'},
        )

    def test_fetch_alert_reports_http_status(self):
        self._prime_failures('svc', 2)
        c = self._checker()
        err = urllib.error.HTTPError('https://example.com/x', 503,
                                     'Service Unavailable', {}, io.BytesIO(b''))
        self.addCleanup(err.close)
        with patch('urllib.request.urlopen', side_effect=err):
            c.fetch('https://example.com/x', 'svc')
        self.assertEqual(
            c.updates,
            {'DOWN:example.com: HTTP 503 Service Unavailable '
             '(3 consecutive failures)'},
        )

    def test_fetch_alert_count_reflects_prior_failures(self):
        """The count is the persisted consecutive total, so a long outage
        reads as such rather than always saying 3."""
        self._prime_failures('svc', 5)
        c = self._checker()
        with patch('urllib.request.urlopen',
                   side_effect=TimeoutError('timed out')):
            c.fetch('https://example.com/x', 'svc')
        self.assertEqual(
            c.updates,
            {'DOWN:example.com: TimeoutError: timed out '
             '(6 consecutive failures)'},
        )

    def test_describe_fetch_error(self):
        """One line per failure: type + message, URLError unwrapped to its
        cause, HTTPError reduced to its status, whitespace collapsed, and
        no dangling colon when an exception carries no message."""
        cases = [
            (urllib.error.HTTPError('https://x/', 503, 'Service Unavailable',
                                    {}, io.BytesIO(b'')),
             'HTTP 503 Service Unavailable'),
            (urllib.error.URLError(
                socket.gaierror(-2, 'Name or service not known')),
             'gaierror: [Errno -2] Name or service not known'),
            (urllib.error.URLError(TimeoutError('timed out')),
             'TimeoutError: timed out'),
            (urllib.error.URLError('unknown url type: foo'),
             'URLError: <urlopen error unknown url type: foo>'),
            (TimeoutError('timed out'), 'TimeoutError: timed out'),
            (ConnectionRefusedError(111, 'Connection refused'),
             'ConnectionRefusedError: [Errno 111] Connection refused'),
            (EOFError('Compressed file ended before the end-of-stream '
                      'marker was reached'),
             'EOFError: Compressed file ended before the end-of-stream '
             'marker was reached'),
            (LookupError('unknown encoding: totally-bogus-charset'),
             'LookupError: unknown encoding: totally-bogus-charset'),
            (OSError('first line\n    second   line'),
             'OSError: first line second line'),
            (OSError(), 'OSError'),
        ]
        for exc, expected in cases:
            if isinstance(exc, urllib.error.HTTPError):
                self.addCleanup(exc.close)
            with self.subTest(exc=repr(exc)):
                self.assertEqual(nt.Checker._describe_fetch_error(exc), expected)

    def test_fetch_handles_corrupt_deflate_body(self):
        """zlib.error from a corrupt Content-Encoding: deflate body must not
        escape fetch() — it's not an OSError subclass, so without explicit
        handling it would crash the whole threaded run instead of being
        treated as an ordinary fetch failure."""
        c = self._checker()
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read1.side_effect = io.BytesIO(b'not valid zlib data at all').read1
        mock_resp.headers.get_content_charset.return_value = 'utf-8'
        mock_resp.headers.get.side_effect = self._content_encoding('deflate')
        with patch('urllib.request.urlopen', return_value=mock_resp):
            result = c.fetch('https://example.com/x', 'svc')
        self.assertFalse(result)
        self.assertEqual(self.ftrack._counts.get('svc', 0), 1)

    def test_fetch_handles_truncated_gzip(self):
        """EOFError from a truncated Content-Encoding: gzip body must not
        escape fetch() — it's not an OSError subclass, so without explicit
        handling it would crash the whole threaded run instead of being
        treated as an ordinary fetch failure."""
        c = self._checker()
        full = gzip.compress(b'hello world' * 50)
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read1.side_effect = io.BytesIO(full[:len(full)//2]).read1
        mock_resp.headers.get_content_charset.return_value = 'utf-8'
        mock_resp.headers.get.side_effect = self._content_encoding('gzip')
        with patch('urllib.request.urlopen', return_value=mock_resp):
            result = c.fetch('https://example.com/x', 'svc')
        self.assertFalse(result)
        self.assertEqual(self.ftrack._counts.get('svc', 0), 1)

    def test_fetch_handles_valid_gzip_body(self):
        """The happy-path counterpart to test_fetch_handles_truncated_gzip:
        a well-formed Content-Encoding: gzip body must be decompressed and
        decoded into _page. Load-bearing: the script advertises gzip via
        Accept-Encoding, so any server honoring it routes every successful
        fetch through gzip.decompress() -- yet only the truncated failure
        case was covered, leaving the primary decode path untested."""
        c = self._checker()
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read1.side_effect = io.BytesIO(gzip.compress(b'<html>gzipped body</html>' * 10)).read1
        mock_resp.headers.get_content_charset.return_value = 'utf-8'
        mock_resp.headers.get.side_effect = self._content_encoding('gzip')
        with patch('urllib.request.urlopen', return_value=mock_resp):
            result = c.fetch('https://example.com/x', 'svc')
        self.assertTrue(result)
        self.assertIn('<html>gzipped body</html>', c._page)
        self.assertEqual(self.ftrack._counts.get('svc', 0), 0)

    def test_fetch_handles_raw_headerless_deflate(self):
        """RFC 1950 (zlib-wrapped) is the correct interpretation of a
        Content-Encoding: deflate response, but some servers actually send
        raw, headerless RFC 1951 deflate despite the label. zlib.decompress()
        with default wbits expects the zlib wrapper and raises on this --
        must fall back to raw deflate (negative wbits) rather than treating
        a merely-mislabeled-but-valid body as a fetch failure."""
        c = self._checker()
        co = zlib.compressobj(wbits=-15)
        raw_deflate_body = co.compress(b'hello world' * 50) + co.flush()
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read1.side_effect = io.BytesIO(raw_deflate_body).read1
        mock_resp.headers.get_content_charset.return_value = 'utf-8'
        mock_resp.headers.get.side_effect = self._content_encoding('deflate')
        with patch('urllib.request.urlopen', return_value=mock_resp):
            result = c.fetch('https://example.com/x', 'svc')
        self.assertTrue(result)
        self.assertIn('hello world', c._page)
        self.assertEqual(self.ftrack._counts.get('svc', 0), 0)

    def test_fetch_handles_unknown_charset(self):
        """LookupError from a garbage charset name in Content-Type must not
        escape fetch() either."""
        c = self._checker()
        mock_resp = MagicMock()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.read1.side_effect = io.BytesIO(b'hello world' * 50).read1
        mock_resp.headers.get_content_charset.return_value = 'totally-bogus-charset'
        mock_resp.headers.get.side_effect = self._content_encoding('')
        with patch('urllib.request.urlopen', return_value=mock_resp):
            result = c.fetch('https://example.com/x', 'svc')
        self.assertFalse(result)
        self.assertEqual(self.ftrack._counts.get('svc', 0), 1)

    def test_fetch_counts_malformed_responses_as_failures(self):
        """What raises ValueError is as much the server's fault as a
        dropped connection. It used to end the whole checker, although the
        Ubuntu one, say, has a cache for exactly this."""
        page = b'x' * 400

        def ok(content_type):
            return (b'HTTP/1.1 200 OK\r\nContent-Length: 400\r\n'
                    b'Content-Type: ' + content_type + b'\r\n\r\n' + page)

        def moved(location):
            return b'HTTP/1.1 302 Found\r\nLocation: ' + location + b'\r\n\r\n'

        for run, response in enumerate((
                ok(b'text/html; charset=undefined'),
                ok(b'text/html; charset=idna'),
                ok(b'text/html; charset="utf\x00-8"'),
                moved(b'http://[/'),
                moved(b'http://a..b/')), start=1):
            with self.subTest(response=response[:80]):
                c = self._checker()
                c._page = 'previous response'
                sock = MagicMock()
                sock.makefile.return_value = io.BytesIO(response)

                def connect(address, *args):
                    # The real one starts with this, and a..b has no such form.
                    address[0].encode('idna')
                    return sock

                with patch('socket.create_connection', side_effect=connect):
                    self.assertFalse(c.fetch('http://example.com/x', 'svc'))
                self.assertRegex(c._last_failure_reason, '^(Value|Unicode.*)Error: ')
                self.assertEqual(c._page, '')
                self.assertEqual(self.ftrack.count('svc'), run)
                self.assertEqual(len(c.updates), int(run >= 3))

    def test_fetch_handles_dropped_connection(self):
        """A connection that drops mid-response raises
        http.client.HTTPException (e.g. IncompleteRead), also not an
        OSError/URLError subclass."""
        c = self._checker()
        with patch('urllib.request.urlopen',
                   side_effect=http.client.IncompleteRead(b'partial')):
            result = c.fetch('https://example.com/x', 'svc')
        self.assertFalse(result)
        self.assertEqual(self.ftrack._counts.get('svc', 0), 1)

    def test_fetch_encoded_size_limit_uses_failure_threshold(self):
        c = self._checker()
        c._MAX_FETCH_BYTES = 8
        for run in range(1, 4):
            c.updates.clear()
            with patch('urllib.request.urlopen', return_value=http_response(b'x' * 9)):
                self.assertFalse(c.fetch('https://example.com/x', 'svc'))
            self.assertEqual(self.ftrack.count('svc'), run)
            self.assertEqual(bool(c.updates), run >= 3)
        self.assertIn('encoded response exceeds 8 bytes', next(iter(c.updates)))

    def test_fetch_bounds_decompression_for_each_supported_encoding(self):
        """The limit has to stop the decompression itself. Checking the
        length afterwards would also refuse the page, but only once all of
        it is in memory."""
        body = b'x' * (8 << 20)
        raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_body = raw.compress(body) + raw.flush()
        for encoding, encoded in (('gzip', gzip.compress(body)),
                                  ('deflate', zlib.compress(body)),
                                  ('deflate', raw_body)):
            with self.subTest(encoding=encoding, wrapped=encoded is not raw_body):
                c = self._checker()
                c._MAX_DECODED_BYTES = 32
                with patch('urllib.request.urlopen',
                           return_value=http_response(encoded, encoding)):
                    tracemalloc.start()
                    try:
                        self.assertFalse(c.fetch('https://example.com/x', 'svc'))
                        _, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                self.assertLess(peak, 1 << 20)
                self.assertIn('decoded response exceeds 32 bytes', c._last_failure_reason)
                self.assertEqual(c._page, '')

    def test_fetch_accepts_bodies_exactly_at_size_limits(self):
        body = b'x' * 32
        for encoding, encoded in (('', body), ('GZip', gzip.compress(body)),
                                  ('deflate', zlib.compress(body))):
            with self.subTest(encoding=encoding):
                c = self._checker()
                c._MAX_FETCH_BYTES = len(encoded)
                c._MAX_DECODED_BYTES = len(body)
                with patch('urllib.request.urlopen',
                           return_value=http_response(encoded, encoding)):
                    self.assertTrue(c.fetch('https://example.com/x', 'svc'))
                self.assertEqual(c._page, body.decode())

    def test_fetch_stops_a_slow_stream_by_elapsed_budget(self):
        c = self._checker()
        c._FETCH_BUDGET = 1
        elapsed = [0.0]
        response = http_response(b'xxxxx')

        def trickle(size):
            elapsed[0] += 0.4
            return b'x'

        response.read1 = MagicMock(side_effect=trickle)
        with patch('time.monotonic', side_effect=lambda: elapsed[0]), \
             patch('urllib.request.urlopen', return_value=response):
            self.assertFalse(c.fetch('https://example.com/x', 'svc'))
        self.assertEqual(response.read1.call_count, 3)
        self.assertEqual(self.ftrack.count('svc'), 1)

    def test_fetch_checks_elapsed_time_after_opening(self):
        c = self._checker()
        c._FETCH_BUDGET = 1
        elapsed = [0.0]
        response = http_response(b'content')
        response.read1 = MagicMock(wraps=response.read1)

        def open_response(*args, **kwargs):
            elapsed[0] = 2.0
            return response

        with patch('time.monotonic', side_effect=lambda: elapsed[0]), \
             patch('urllib.request.urlopen', side_effect=open_response):
            self.assertFalse(c.fetch('https://example.com/x', 'svc'))
        response.read1.assert_not_called()

    def test_fetch_handles_a_connection_drop_after_partial_body(self):
        c = self._checker()
        c._page = 'previous response'
        response = http_response(b'')
        response.read1 = MagicMock(side_effect=[
            b'partial', http.client.IncompleteRead(b'broken')])
        with patch('urllib.request.urlopen', return_value=response):
            self.assertFalse(c.fetch('https://example.com/x', 'svc'))
        self.assertEqual(c._page, '')
        self.assertEqual(self.ftrack.count('svc'), 1)

    def test_fetch_rejects_premature_eof_with_content_length(self):
        # Unlike read(), HTTPResponse.read1() returns EOF without raising
        # IncompleteRead when Content-Length still promises more bytes.
        # Use the real response parser rather than mocking that exception.
        c = self._checker()
        body = b'a plausible partial page' + b' ' * 300
        headers = f'Content-Length: {len(body) + 100}\r\n'.encode()
        for run in range(1, 4):
            c.updates.clear()
            c._page = 'previous response'
            with patch('urllib.request.urlopen',
                       return_value=http_wire_response(body, headers)):
                self.assertFalse(c.fetch('https://example.com/x', 'svc'))
            self.assertEqual(c._page, '')
            self.assertEqual(self.ftrack.count('svc'), run)
            self.assertEqual(bool(c.updates), run >= 3)
        self.assertIn('IncompleteRead', next(iter(c.updates)))

    def test_fetch_accepts_complete_http_message_framing(self):
        body = b'a complete page' * 30
        compressed = gzip.compress(body)
        cases = [
            (body, f'Content-Length: {len(body)}\r\n'.encode()),
            (compressed, (f'Content-Length: {len(compressed)}\r\n'
                          'Content-Encoding: gzip\r\n').encode()),
            (body, b'Connection: close\r\n'),
            # Transfer-Encoding takes precedence over Content-Length.
            (f'{len(body):x}\r\n'.encode() + body + b'\r\n0\r\n\r\n',
             b'Transfer-Encoding: chunked\r\nContent-Length: 9999\r\n'),
        ]
        for encoded, headers in cases:
            with self.subTest(headers=headers):
                c = self._checker()
                self.ftrack.increment('svc')
                with patch('urllib.request.urlopen',
                           return_value=http_wire_response(encoded, headers)):
                    self.assertTrue(c.fetch('https://example.com/x', 'svc'))
                self.assertEqual(c._page, body.decode())
                self.assertEqual(self.ftrack.count('svc'), 0)

    def test_stale_cache_status_checks_the_first_word_of_every_entry(self):
        stale = b'X-Cache-Status: STALE from content-cache-il3/1\r\n'
        cases = [
            (stale, 'STALE from content-cache-il3/1'),
            (b'X-Cache-Status: UPDATING from content-cache-il3/1\r\n',
             'UPDATING from content-cache-il3/1'),
            (b'X-Cache-Status: stale from node\r\n', 'stale from node'),
            # Layered caches: an inner STALE behind an outer HIT, both as
            # separate header lines and folded into one value.
            (b'X-Cache-Status: HIT from edge\r\n' + stale,
             'STALE from content-cache-il3/1'),
            (b'X-Cache-Status: HIT from edge, STALE from inner\r\n',
             'STALE from inner'),
            # Fresh answers, including a host whose name contains "stale".
            (b'X-Cache-Status: HIT from stale-node-1\r\n', None),
            (b'X-Cache-Status: REVALIDATED from content-cache-il3/1\r\n', None),
            (b'X-Cache-Status: EXPIRED from content-cache-il3/1\r\n', None),
            (b'X-Cache-Status: MISS\r\nX-Cache-Status:\r\n', None),
            (b'', None),
        ]
        for headers, expected in cases:
            with self.subTest(headers=headers):
                response = http_wire_response(b'', headers + b'Content-Length: 0\r\n')
                self.assertEqual(nt.Checker._stale_cache_status(response.headers),
                                 expected)

    def test_fetch_counts_a_stale_answer_as_a_failure_only_when_opted_in(self):
        body = b'an old copy of the page' + b' ' * 300
        headers = (f'Content-Length: {len(body)}\r\n'
                   'X-Cache-Status: STALE from content-cache-il3/1\r\n').encode()
        c = self._checker()
        c._STALE_IS_FAILURE_NAMES = frozenset({'svc'})
        self._prime_failures('svc', 2)
        self._prime_failures('other', 2)
        c._page = 'previous response'
        with patch('urllib.request.urlopen',
                   return_value=http_wire_response(body, headers)):
            self.assertFalse(c.fetch('https://example.com/x', 'svc'))
        self.assertEqual(c._page, '')
        self.assertEqual(self.ftrack.count('svc'), 3)
        self.assertEqual(c.updates, {
            'DOWN:example.com: StaleResponseError: served from an expired '
            'cache entry (X-Cache-Status: STALE from content-cache-il3/1) '
            '(3 consecutive failures)'})
        # Every other source keeps using the page it was given.
        c.updates.clear()
        with patch('urllib.request.urlopen',
                   return_value=http_wire_response(body, headers)):
            self.assertTrue(c.fetch('https://example.com/x', 'other'))
        self.assertEqual(c._page, body.decode())
        self.assertEqual(self.ftrack.count('other'), 0)
        self.assertEqual(c.updates, set())

    def test_body_ok_alerts_on_empty_page(self):
        """body_ok fires when page is empty."""
        c = self._checker()
        c._page = ''
        self.assertFalse(c.body_ok('test-domain'))
        self.assertIn('test-domain', c.updates)

    def test_body_ok_alerts_on_short_page(self):
        """body_ok fires when page is below the 250-byte minimum."""
        c = self._checker()
        c._page = 'x' * 100
        self.assertFalse(c.body_ok('test-domain'))
        self.assertIn('test-domain', c.updates)

    def test_body_ok_passes_on_adequate_page(self):
        """body_ok returns True when page exceeds the minimum."""
        c = self._checker()
        c._page = 'x' * 300
        self.assertTrue(c.body_ok('test-domain'))
        self.assertEqual(c.updates, set())

    def test_body_ok_respects_custom_min_len(self):
        """body_ok respects a custom min_len argument."""
        c = self._checker()
        c._page = 'x' * 50
        self.assertFalse(c.body_ok('test-domain', min_len=100))
        self.assertIn('test-domain', c.updates)


class TestCheckerRunExceptionSafety(unittest.TestCase):
    """Checker.run() must not let an unexpected exception in check() escape.

    Uncaught, it would surface via future.result() in main(), aborting the
    whole threaded run: every other checker's results get dropped,
    failures.save() never runs, and display.close() never runs. run()
    catches it, turns it into its own alert, and marks the display with
    the (previously unused) red error state instead."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ftrack = nt.FailureTracker(self.tmp / 'f.json', 3)

    def test_exception_becomes_alert_not_crash(self):
        c = make_checker(nt.AlmaChecker, self.tmp, failures=self.ftrack)
        c.check = MagicMock(side_effect=KeyError('name'))
        updates = c.run()  # must not raise
        self.assertEqual(updates, {"EXCEPTION:AlmaChecker: KeyError: 'name'"})

    def test_exception_alert_says_what_went_wrong(self):
        """The alert is all that is left of a crash, and the message alone
        can be empty."""
        for error, expected in ((AssertionError(), 'AssertionError'),
                                (ValueError('first\n  second'), 'ValueError: first second')):
            with self.subTest(error=error):
                c = make_checker(nt.AlmaChecker, self.tmp, failures=self.ftrack)
                c.check = MagicMock(side_effect=error)
                self.assertEqual(c.run(), {f'EXCEPTION:AlmaChecker: {expected}'})

    def test_exception_marks_display_errored_not_finished(self):
        display = MagicMock()
        c = make_checker(nt.AlmaChecker, self.tmp, failures=self.ftrack, display=display)
        c.check = MagicMock(side_effect=RuntimeError('boom'))
        c.run()
        display.error.assert_called_once_with('AlmaChecker')
        display.finish.assert_not_called()

    def test_clean_run_still_uses_finish_not_error(self):
        """A normal (non-crashing) run must still go through finish(), not
        error() -- the try/except shouldn't change behavior on the happy path."""
        display = MagicMock()
        c = make_checker(nt.AlmaChecker, self.tmp, failures=self.ftrack, display=display)
        c.fetch = fake_fetch_fn(c, '<html>no isos links</html>')
        c.run()
        display.finish.assert_called_once()
        display.error.assert_not_called()


# MintChecker

MINT_INDEX = (
    '<a href="21.3/">21.3/</a>'
    '<a href="22.0/">22.0/</a>'
)

MINT_VER = (
    '<a href="linuxmint-22.0-cinnamon-64bit.iso">linuxmint-22.0-cinnamon-64bit.iso</a>'
    '<a href="linuxmint-22.0-mate-64bit.iso">linuxmint-22.0-mate-64bit.iso</a>'
)

MINT_ISOS = ['linuxmint-22.0-cinnamon-64bit.iso', 'linuxmint-22.0-mate-64bit.iso']

# download_all.php support-page fixtures. Each supported release takes
# one table row; the version cell is <td rowspan="3">X.Y</td> (bare
# form for a brand-new major). The codename cells are not parsed.
def mint_support_page(*versions, lmde=()):
    return ('<table><tr><th>Version</th><th>Codename</th><th>Edition</th>'
            '<th>Package base</th><th>Status</th></tr>' + ''.join(
                f'<tr><td rowspan="3">{v}</td><td rowspan="3">Example</td>'
                f'<td>Cinnamon</td><td rowspan="3">{base}</td>'
                '<td rowspan="3">Long term support release</td></tr>'
                for v, base in ([(v, 'Ubuntu') for v in versions]
                                + [(v, 'Debian Trixie') for v in lmde])) + '</table>')


MINT_SUPPORTED = mint_support_page('22.0')
MINT_SUPPORTED_BOTH = mint_support_page('22.0', '21.3')
# LMDE has its own version numbers and a Debian package base.
MINT_SUPPORTED_LMDE = mint_support_page('22.0', lmde=('7',))
MINT_VER_21_3 = (
    '<a href="linuxmint-21.3-cinnamon-64bit.iso">linuxmint-21.3-cinnamon-64bit.iso</a>'
    '<a href="linuxmint-21.3-mate-64bit.iso">linuxmint-21.3-mate-64bit.iso</a>'
)


class TestMintChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, status='', pages=None):
        if pages is None:
            # Default: index, current version's directory, then the
            # support page. Tests exercising per-version tracking pass a
            # longer sequence; each listed version with local files
            # appends its own directory page in ascending version order.
            pages = [MINT_INDEX, MINT_VER, MINT_SUPPORTED]
        c = make_checker(nt.MintChecker, self.tmp, known_torrents=status)
        c.fetch = fake_fetch_seq(c, pages)
        c.check()
        return c.updates

    def test_version_bump_grouped_not_per_file(self):
        """A version bump collapses to one grouped NEW for the new
        release plus one grouped EOL for the old release's local files
        (unlisted on the support page), instead of one alert per
        edition."""
        for ed in ('cinnamon', 'mate'):
            (self.tmp / f'linuxmint-21.3-{ed}-64bit.iso').write_bytes(b'x' * 100)
        updates = self._run()
        self.assertEqual(updates, {'NEW:Linux-Mint-22.0', 'EOL:Linux-Mint-21.3'})

    def test_no_alert_when_current_version_fully_present(self):
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertEqual(updates, set())

    def test_missing_file_within_current_version_alerts_individually(self):
        """Once mirroring for the current release has started, a file
        that's still missing alerts by name instead of waiting on the
        group alert."""
        (self.tmp / 'linuxmint-22.0-cinnamon-64bit.iso').write_bytes(b'x' * 100)
        updates = self._run(status='linuxmint-22.0-cinnamon-64bit.iso')
        self.assertEqual(updates, {'NEW:linuxmint-22.0-mate-64bit.iso'})

    def test_orphan_within_current_version_alerts(self):
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        # mate exists on disk but isn't tracked by transmission
        updates = self._run(status='linuxmint-22.0-cinnamon-64bit.iso')
        self.assertEqual(updates, {'ORPHAN:linuxmint-22.0-mate-64bit.iso'})

    def test_stale_same_version_file_alerts_individually(self):
        """A file matching the CURRENT version but no longer listed isn't
        something a version-level alert can express, so it should still
        surface by name."""
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        (self.tmp / 'linuxmint-22.0-oldvariant-64bit.iso').write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertEqual(updates, {'STALE:linuxmint-22.0-oldvariant-64bit.iso'})

    def test_missing_all_local_isos_alerts(self):
        # ISOs are in status (so no NEW: per file) but none exist on disk
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertEqual(updates, {'MISSING:linuxmint-*.iso', 'NEW:Linux-Mint-22.0'})

    def test_no_missing_alert_when_local_iso_exists(self):
        p = self.tmp / 'linuxmint-22.0-cinnamon-64bit.iso'
        p.write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertNotIn('MISSING:linuxmint-*.iso', updates)

    def test_selects_highest_version(self):
        """Only ISOs from the highest version (22.0) are checked, not 21.3."""
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertFalse(
            any('21.3' in u for u in updates),
            f'Unexpected 21.3 alert in: {updates}',
        )

    def test_malformed_index_alerts(self):
        c = make_checker(nt.MintChecker, self.tmp)
        c.fetch = fake_fetch_fn(c, '<html>no versions here</html>')
        c.check()
        self.assertIn('MALFORMED:Linux-Mint', c.updates)

    def test_malformed_version_page_alerts(self):
        c = make_checker(nt.MintChecker, self.tmp)
        c.fetch = fake_fetch_seq(c, [MINT_INDEX, '<html>no isos here</html>'])
        c.check()
        self.assertIn('MALFORMED:Linux-Mint-22.0', c.updates)

    def test_bare_major_directory_detected_as_current(self):
        """pub.linuxmint.io/stable/ lists a brand-new major as a bare,
        dot-less directory (e.g. '23/') before its first point release
        exists -- confirmed against the real, live index, which still
        shows this pattern historically (20/, 21/, 22/ each preceded
        their first dotted point release). The old [0-9]+\\.[0-9]+-only
        regex couldn't see that entry at all, so a fully-mirrored old
        major would report a clean run with zero alerts even though an
        entire new major release existed and nothing had been mirrored
        for it -- the exact silent-failure case this script exists to
        catch. Verifies the new major is picked as current once it has
        its own ISOs listed."""
        bare_major_index = (
            '<a href="22.1/">22.1/</a>'
            '<a href="22.2/">22.2/</a>'
            '<a href="22.3/">22.3/</a>'
            '<a href="23/">23/</a>'
        )
        v23_page = '<a href="linuxmint-23-cinnamon-64bit.iso">linuxmint-23-cinnamon-64bit.iso</a>'
        # The support page still lists 22.3 alongside the new bare
        # major; 22.3's own directory page lists the two local files, so
        # the per-version scan finds nothing new or dropped.
        support_22_3_and_23 = mint_support_page('22.3', '23')
        v22_3_page = (
            '<a href="linuxmint-22.3-cinnamon-64bit.iso">linuxmint-22.3-cinnamon-64bit.iso</a>'
            '<a href="linuxmint-22.3-mate-64bit.iso">linuxmint-22.3-mate-64bit.iso</a>'
        )
        for iso in ('linuxmint-22.3-cinnamon-64bit.iso', 'linuxmint-22.3-mate-64bit.iso'):
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(
            status='linuxmint-22.3-cinnamon-64bit.iso linuxmint-22.3-mate-64bit.iso',
            pages=[bare_major_index, v23_page, support_22_3_and_23, v22_3_page],
        )
        self.assertEqual(updates, {'NEW:Linux-Mint-23'})

    def test_bare_major_directory_with_no_isos_yet_alerts_rather_than_silence(self):
        """Even in the narrower window where the new major's own directory
        genuinely has no ISOs published yet, the checker should say
        something (MALFORMED, matching the same convention used
        everywhere else in this codebase for 'found the structure but not
        the expected content') rather than silently staying locked onto
        the previous major forever."""
        bare_major_index = (
            '<a href="22.1/">22.1/</a>'
            '<a href="22.2/">22.2/</a>'
            '<a href="22.3/">22.3/</a>'
            '<a href="23/">23/</a>'
        )
        for iso in ('linuxmint-22.3-cinnamon-64bit.iso', 'linuxmint-22.3-mate-64bit.iso'):
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(
            status='linuxmint-22.3-cinnamon-64bit.iso linuxmint-22.3-mate-64bit.iso',
            pages=[bare_major_index, '<html>nothing published yet</html>',
                   mint_support_page('22.3'),
                   '<a href="linuxmint-22.3-cinnamon-64bit.iso">'
                   '<a href="linuxmint-22.3-mate-64bit.iso">'],
        )
        self.assertEqual(updates, {'MALFORMED:Linux-Mint-23'})

    def _run_without_directory(self, broken, local, page=None):
        """A run in which 22.0, the newest release, or another one has a
        directory that can't be read, or holds this page instead. Counts
        failures like fetch() does. 22.0 and 21.3 are supported."""
        pages = {
            'Linux-Mint': '<a href="20.3/">20.3/</a>' + MINT_INDEX,
            'Linux-Mint-22.0': MINT_VER,
            'Linux-Mint-21.3': MINT_VER_21_3,
            'Linux-Mint-Supported': MINT_SUPPORTED_BOTH,
        }
        for name in local:
            (self.tmp / name).write_bytes(b'x')
        c = make_checker(nt.MintChecker, self.tmp, known_torrents=' '.join(local))

        def fetch(url, name):
            if name == broken and page is None:
                c._page = ''
                c._record_failure(name, 'pub.linuxmint.io', 'HTTP 503')
                return False
            c._page = page if name == broken else pages[name] + _PAD
            return True

        c.fetch = fetch
        c.check()
        return c.updates

    def test_an_unreadable_directory_only_hides_its_own_release(self):
        """A failure isn't reported until the third run. If it also hid the
        alerts for other releases, the runs before that would come out
        clean and look like a recovery. That went for the newest release's
        directory, while any other was only skipped."""
        eol = 'linuxmint-20.3-cinnamon-64bit.iso'
        mate = 'linuxmint-21.3-mate-64bit.iso'
        for broken, local, expected in (
                ('Linux-Mint-22.0', [*MINT_ISOS, eol],
                 {'EOL:Linux-Mint-20.3', 'NEW:Linux-Mint-21.3'}),
                ('Linux-Mint-22.0', [*MINT_ISOS, mate],
                 {'NEW:linuxmint-21.3-cinnamon-64bit.iso'}),
                ('Linux-Mint-21.3', [MINT_ISOS[0], mate, eol],
                 {'EOL:Linux-Mint-20.3', f'NEW:{MINT_ISOS[1]}'})):
            # Not fetched, cut short, and without a single ISO.
            for page, alert in ((None, set()), ('<html>', {'pub.linuxmint.io'}),
                                ('<html>' + _PAD, {f'MALFORMED:{broken}'})):
                with self.subTest(broken=broken, local=local, page=page):
                    for path in self.tmp.glob('*.iso'):
                        path.unlink()
                    self.assertEqual(
                        self._run_without_directory(broken, local, page), expected | alert)

    def test_newest_release_stays_new_while_its_directory_is_unreadable(self):
        """Nothing of it is mirrored, whatever its listing says, unless
        that is known to be empty."""
        for local, others in (([], {'MISSING:linuxmint-*.iso'}),
                              (['linuxmint-21.3-cinnamon-64bit.iso',
                                'linuxmint-21.3-mate-64bit.iso'], set())):
            for page, expected in ((None, {'NEW:Linux-Mint-22.0'}),
                                   ('<html>', {'NEW:Linux-Mint-22.0', 'pub.linuxmint.io'}),
                                   ('<html>' + _PAD, {'MALFORMED:Linux-Mint-22.0'})):
                with self.subTest(local=local, page=page):
                    self.assertEqual(self._run_without_directory(
                        'Linux-Mint-22.0', local, page), expected | others)

    def test_bare_major_filenames_also_recognized_not_just_the_directory(self):
        """Confirmed against a live Mint mirror: the very first release of
        a major uses BARE filenames too (linuxmint-22-cinnamon-64bit.iso,
        no dot), not just a bare directory. _version_of() originally still
        required a dot, so even after the directory-listing fix correctly
        identified a new bare major as current, local_current could never
        match its own (also bare) filenames -- a fully-mirrored, fully-
        known release would report NEW:Linux-Mint-VER on every single run
        forever, the opposite failure from the original silence bug."""
        bare_major_index = '<a href="22.3/">22.3/</a><a href="23/">23/</a>'
        v23_page = (
            '<a href="linuxmint-23-cinnamon-64bit.iso">linuxmint-23-cinnamon-64bit.iso</a>'
            '<a href="linuxmint-23-mate-64bit.iso">linuxmint-23-mate-64bit.iso</a>'
        )
        for iso in ('linuxmint-23-cinnamon-64bit.iso', 'linuxmint-23-mate-64bit.iso'):
            (self.tmp / iso).write_bytes(b'x' * 100)
        # The support page lists only the new major; a 22.3 row would
        # add a NEW:Linux-Mint-22.3 alert (no local 22.3 files here).
        support_23_only = mint_support_page('23')
        updates = self._run(
            status='linuxmint-23-cinnamon-64bit.iso linuxmint-23-mate-64bit.iso',
            pages=[bare_major_index, v23_page, support_23_only],
        )
        self.assertEqual(updates, set())

    def test_unlisted_version_locals_alert_grouped_eol(self):
        """Local ISOs for a version the support page no longer lists are
        past EOL: one grouped alert per version, not one per file."""
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        for ed in ('cinnamon', 'mate'):
            (self.tmp / f'linuxmint-20.3-{ed}-64bit.iso').write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertEqual(updates, {'EOL:Linux-Mint-20.3'})

    def test_still_supported_version_fully_mirrored_is_silent(self):
        """Regression for the old grouped STALE: a version still listed
        on the support page used to alert STALE:Linux-Mint-VER the
        moment a newer current shipped, even with every local file
        present and tracked; it is now tracked per-version and reports
        nothing."""
        local = MINT_ISOS + [
            'linuxmint-21.3-cinnamon-64bit.iso',
            'linuxmint-21.3-mate-64bit.iso',
        ]
        for iso in local:
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(
            status=' '.join(local),
            pages=[MINT_INDEX, MINT_VER, MINT_SUPPORTED_BOTH, MINT_VER_21_3],
        )
        self.assertEqual(updates, set())

    def test_supported_version_not_yet_mirrored_alerts_new_without_fetch(self):
        """A listed version with no local ISOs alerts NEW:Linux-Mint-VER
        and must not fetch its directory; the page sequence deliberately
        ends at the support page, so any over-fetch raises StopIteration."""
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(
            status=' '.join(MINT_ISOS),
            pages=[MINT_INDEX, MINT_VER, MINT_SUPPORTED_BOTH],
        )
        self.assertEqual(updates, {'NEW:Linux-Mint-21.3'})

    def test_supported_version_partially_mirrored_checks_per_file(self):
        """Once any local file exists for a listed version, its directory
        is fetched lazily and per-file checks run against it: the
        missing edition surfaces by name instead of waiting on the
        group."""
        local = MINT_ISOS + ['linuxmint-21.3-cinnamon-64bit.iso']
        for iso in local:
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(
            status=' '.join(local),
            pages=[MINT_INDEX, MINT_VER, MINT_SUPPORTED_BOTH, MINT_VER_21_3],
        )
        self.assertEqual(updates, {'NEW:linuxmint-21.3-mate-64bit.iso'})

    def test_supported_version_dir_fetch_failure_stays_silent(self):
        """A failed directory fetch for one supported version skips only
        that version (fail-open per version); the other versions' alerts
        still fire and the run does not crash. The interception is by URL
        so the simulated outage remains scoped to one directory."""
        index = (
            '<a href="19.3/">19.3/</a>'
            '<a href="20.3/">20.3/</a>'
            '<a href="21.3/">21.3/</a>'
            '<a href="22.0/">22.0/</a>'
        )
        support = mint_support_page('22.0', '21.3', '20.3')
        local = MINT_ISOS + [
            'linuxmint-21.3-cinnamon-64bit.iso',
            'linuxmint-19.3-cinnamon-64bit.iso',
        ]
        for iso in local:
            (self.tmp / iso).write_bytes(b'x' * 100)
        c = make_checker(nt.MintChecker, self.tmp,
                         known_torrents=' '.join(local))
        seq = fake_fetch_seq(c, [index, MINT_VER, support])

        def _fetch(url, name):
            if '21.3' in url:
                return False
            return seq(url, name)

        c.fetch = _fetch
        c.check()
        self.assertEqual(
            c.updates, {'NEW:Linux-Mint-20.3', 'EOL:Linux-Mint-19.3'})

    def test_directory_failures_accumulate_despite_healthy_siblings(self):
        """Real fetch bookkeeping must survive healthy sibling requests;
        fake_fetch_seq skips the counters and cannot expose this bug."""
        local = MINT_ISOS + ['linuxmint-21.3-cinnamon-64bit.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x')
        failure_path = self.tmp / 'failures.json'
        healthy = {
            'https://pub.linuxmint.io/stable/': MINT_INDEX,
            'https://pub.linuxmint.io/stable/22.0/': MINT_VER,
            'https://linuxmint.com/download_all.php': MINT_SUPPORTED_BOTH,
        }
        recovered = False

        def upstream(request, **kwargs):
            url = request.full_url
            if url.endswith('/21.3/'):
                if not recovered:
                    raise urllib.error.URLError('directory unavailable')
                body = MINT_VER_21_3
            else:
                body = healthy[url]
            response = MagicMock()
            response.__enter__.return_value = response
            response.read1.side_effect = io.BytesIO((body + _PAD).encode()).read1
            response.headers.get_content_charset.return_value = 'utf-8'
            response.headers.get.return_value = ''
            return response

        for run in range(1, 6):
            tracker = nt.FailureTracker(failure_path, 3)
            c = make_checker(nt.MintChecker, self.tmp, ' '.join(local),
                             failures=tracker)
            with patch('urllib.request.urlopen', side_effect=upstream):
                c.check()
            tracker.save()
            self.assertEqual(tracker.count('Linux-Mint-21.3'), run)
            self.assertEqual(tracker.count('Linux-Mint-22.0'), 0)
            self.assertEqual(bool(c.updates), run >= 3)
            if run >= 3:
                self.assertTrue(any(u.startswith('DOWN:pub.linuxmint.io:')
                                    for u in c.updates))

        recovered = True
        tracker = nt.FailureTracker(failure_path, 3)
        c = make_checker(nt.MintChecker, self.tmp, ' '.join(local),
                         failures=tracker)
        with patch('urllib.request.urlopen', side_effect=upstream):
            c.check()
        self.assertEqual(tracker.count('Linux-Mint-21.3'), 0)
        self.assertFalse(any(u.startswith('DOWN:') for u in c.updates))

    def test_support_page_unparseable_alerts_and_fails_open(self):
        """A support page with no version cells alerts MALFORMED and
        fails open: only the current version is tracked and no local
        file is flagged past EOL, since support is now unknown rather
        than disproven."""
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        (self.tmp / 'linuxmint-20.3-cinnamon-64bit.iso').write_bytes(b'x' * 100)
        updates = self._run(
            status=' '.join(MINT_ISOS),
            pages=[MINT_INDEX, MINT_VER, '<html>no version cells here</html>'],
        )
        self.assertEqual(updates, {'MALFORMED:Linux-Mint-Supported'})

    def test_support_page_fetch_failure_fails_open_silently(self):
        """An unfetchable support page fails open without alerting:
        nothing is flagged past EOL and the run does not crash. Keyed by
        fetch name rather than URL because the support page has its own
        'Linux-Mint-Supported' tracker name."""
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        (self.tmp / 'linuxmint-20.3-cinnamon-64bit.iso').write_bytes(b'x' * 100)
        c = make_checker(nt.MintChecker, self.tmp,
                         known_torrents=' '.join(MINT_ISOS))
        seq = fake_fetch_seq(c, [MINT_INDEX, MINT_VER, MINT_SUPPORTED])

        def _fetch(url, name):
            if name == 'Linux-Mint-Supported':
                return False
            return seq(url, name)

        c.fetch = _fetch
        c.check()
        self.assertEqual(c.updates, set())

    def test_unparseable_local_file_alerts_stale_by_name(self):
        """A local linuxmint-*.iso whose name carries no recognizable
        version can't be attributed to any tracked version, so it
        surfaces individually as STALE rather than being swallowed by a
        version-level alert."""
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        (self.tmp / 'linuxmint-broken.iso').write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(MINT_ISOS))
        self.assertEqual(updates, {'STALE:linuxmint-broken.iso'})

    def test_partial_and_lmde_only_support_tables_fail_open(self):
        local = MINT_ISOS + ['linuxmint-21.3-cinnamon-64bit.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x')
        for page in (mint_support_page(lmde=('7',)), MINT_SUPPORTED[:-8],
                     MINT_SUPPORTED.replace('</tr></table>', '</table>'),
                     MINT_SUPPORTED.replace('>Ubuntu<', '>Unknown<'),
                     MINT_SUPPORTED.replace('rowspan="3">22.0', 'rowspan="3">broken')):
            with self.subTest(page=page):
                self.assertEqual(self._run(status=' '.join(local), pages=[
                    MINT_INDEX, MINT_VER, page]), {'MALFORMED:Linux-Mint-Supported'})

    def test_second_support_table_is_malformed_and_keeps_the_cache(self):
        """Only the first table used to be read. With the releases split
        over two, those in the second alerted as EOL, and the shorter list
        replaced the good cache."""
        local = MINT_ISOS + ['linuxmint-21.3-cinnamon-64bit.iso',
                             'linuxmint-21.3-mate-64bit.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x')
        cache = self.tmp / 'mint-supported.json'
        other = '<table><tr><th>Mirror</th><th>Country</th></tr></table>'
        for tables, alerts in (
                (mint_support_page('22.0', '21.3'), set()),
                # Tables about something else don't matter.
                (other + mint_support_page('22.0', '21.3') + other, set()),
                (mint_support_page('22.0') + mint_support_page('21.3'),
                 {'MALFORMED:Linux-Mint-Supported'}),
                (mint_support_page('22.0', '21.3') + other + mint_support_page('20.3'),
                 {'MALFORMED:Linux-Mint-Supported'}),
                (mint_support_page(lmde=('7',)) + mint_support_page('22.0', '21.3'),
                 {'MALFORMED:Linux-Mint-Supported'})):
            with self.subTest(tables=tables):
                self.assertEqual(self._run(status=' '.join(local), pages=[
                    MINT_INDEX, MINT_VER, tables, MINT_VER_21_3]), alerts)
                self.assertEqual(json.loads(cache.read_text()), {
                    'supported': ['21.3', '22.0'], 'archive': ['21.3', '22.0']})

    def test_support_cache_survives_fetch_and_parse_failures(self):
        local = MINT_ISOS + ['linuxmint-20.3-cinnamon-64bit.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x')
        index = '<a href="20.3/">20.3/</a>' + MINT_INDEX
        expected = {'NEW:Linux-Mint-21.3', 'EOL:Linux-Mint-20.3'}
        self.assertEqual(self._run(status=' '.join(local), pages=[
            index, MINT_VER, MINT_SUPPORTED_BOTH]), expected)
        cache = (self.tmp / 'mint-supported.json').read_bytes()
        for bad_page in (None, mint_support_page(lmde=('7',)), MINT_SUPPORTED[:-8]):
            with self.subTest(page=bad_page):
                c = make_checker(nt.MintChecker, self.tmp, ' '.join(local))
                seq = fake_fetch_seq(c, [index, MINT_VER])

                def fetch(url, name):
                    if name == 'Linux-Mint-Supported':
                        c._page = (bad_page or '') + _PAD
                        return bad_page is not None
                    return seq(url, name)

                c.fetch = fetch
                c.check()
                self.assertEqual(c.updates, expected | (
                    {'MALFORMED:Linux-Mint-Supported'} if bad_page else set()))
                self.assertEqual((self.tmp / 'mint-supported.json').read_bytes(), cache)

    def test_cached_absence_cannot_mark_a_later_release_eol(self):
        for name in MINT_ISOS + ['linuxmint-21.4-cinnamon-64bit.iso']:
            (self.tmp / name).write_bytes(b'x')
        c = make_checker(nt.MintChecker, self.tmp, ' '.join(MINT_ISOS))
        c._support_cache_save({'22.0'}, {'20.3', '21.3', '22.0'})
        c.fetch = fake_fetch_seq(c, [MINT_INDEX, MINT_VER, '<html>broken</html>'])
        c.check()
        self.assertEqual(c.updates, {'MALFORMED:Linux-Mint-Supported'})

    def test_invalid_support_cache_is_ignored(self):
        for name in MINT_ISOS + ['linuxmint-21.3-cinnamon-64bit.iso']:
            (self.tmp / name).write_bytes(b'x')
        for payload in (b'\xff', b'[]', b'{"supported":[],"archive":[]}',
                        b'{"supported":["bad"],"archive":["22.0"]}'):
            with self.subTest(payload=payload):
                (self.tmp / 'mint-supported.json').write_bytes(payload)
                self.assertEqual(self._run(status=' '.join(MINT_ISOS), pages=[
                    MINT_INDEX, MINT_VER, '<html>broken</html>']),
                    {'MALFORMED:Linux-Mint-Supported'})

    def test_supported_release_missing_from_archive_is_never_eol(self):
        local = MINT_ISOS + ['linuxmint-23-cinnamon-64bit.iso',
                             'linuxmint-20.3-cinnamon-64bit.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x')
        index = '<a href="20.3/">20.3/</a>' + MINT_INDEX
        for support in (mint_support_page('22.0', '23'), '<html>broken</html>'):
            with self.subTest(support=support):
                expected = {'EOL:Linux-Mint-20.3'}
                if support.startswith('<html>'):
                    expected.add('MALFORMED:Linux-Mint-Supported')
                self.assertEqual(self._run(status=' '.join(local), pages=[
                    index, MINT_VER, support]), expected)
        cached = make_checker(nt.MintChecker, self.tmp)._support_cache_load()
        self.assertEqual(cached, ({'22.0', '23'}, {'20.3', '21.3', '22.0'}))

    def test_support_and_archive_sets_can_be_disjoint(self):
        c = make_checker(nt.MintChecker, self.tmp)
        c._support_cache_save({'23'}, {'22.0'})
        self.assertEqual(c._support_cache_load(), ({'23'}, {'22.0'}))
        c._page = mint_support_page('23')
        self.assertEqual(c._parse_supported(), {'23'})

    def test_failed_support_cache_replace_preserves_cache_and_checks(self):
        for name in MINT_ISOS:
            (self.tmp / name).write_bytes(b'x')
        c = make_checker(nt.MintChecker, self.tmp, MINT_ISOS[0])
        c._support_cache_save({'21.3'}, {'21.3', '22.0'})
        previous = c._supported_cache_path.read_bytes()
        c.fetch = fake_fetch_seq(c, [MINT_INDEX, MINT_VER, MINT_SUPPORTED])
        with patch('os.replace', side_effect=PermissionError('read-only state')):
            c.check()
        self.assertIn('ORPHAN:' + MINT_ISOS[1], c.updates)
        self.assertTrue(any(u.startswith('ERROR:Linux-Mint-Supported-cache:')
                            for u in c.updates))
        self.assertEqual(c._supported_cache_path.read_bytes(), previous)

    def test_lmde_row_on_support_page_is_filtered_out(self):
        """Identify LMDE by package base, even if a version number collides
        with a Mint archive directory. Its artifacts are not linuxmint ISOs.
        """
        for iso in MINT_ISOS:
            (self.tmp / iso).write_bytes(b'x' * 100)
        updates = self._run(
            status=' '.join(MINT_ISOS),
            pages=['<a href="7/">7/</a>' + MINT_INDEX, MINT_VER, MINT_SUPPORTED_LMDE],
        )
        self.assertEqual(updates, set())


# ArchChecker

ARCH_PAGE = '<strong>Current Release:</strong> 2025.06.01'


class TestArchChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, status='', page=ARCH_PAGE):
        c = make_checker(nt.ArchChecker, self.tmp, known_torrents=status)
        c.fetch = fake_fetch_fn(c, page)
        c.check()
        return c.updates

    def test_new_release_alerts(self):
        updates = self._run()
        self.assertIn('NEW:Arch-2025.06.01', updates)

    def test_no_alert_when_current_in_status(self):
        updates = self._run(status='archlinux-2025.06.01-x86_64.iso')
        self.assertNotIn('NEW:Arch-2025.06.01', updates)

    def test_stale_iso_alerted(self):
        old = self.tmp / 'archlinux-2024.01.01-x86_64.iso'
        old.write_bytes(b'x' * 100)
        updates = self._run(status='archlinux-2025.06.01-x86_64.iso')
        self.assertIn('STALE:archlinux-2024.01.01-x86_64.iso', updates)

    def test_malformed_page_alerts(self):
        updates = self._run(page='<html>no release here</html>')
        self.assertIn('MALFORMED:archlinux.org', updates)

    def test_zero_byte_stale_not_alerted(self):
        """Zero-byte files are skipped in the STALE loop."""
        old = self.tmp / 'archlinux-2024.01.01-x86_64.iso'
        old.write_bytes(b'')
        updates = self._run(status='archlinux-2025.06.01-x86_64.iso')
        self.assertNotIn('STALE:archlinux-2024.01.01-x86_64.iso', updates)

    def test_broken_symlink_stale_not_alerted(self):
        """A dangling symlink is skipped like a zero-byte file: glob()
        returns it, but stat() would follow the missing target and raise
        FileNotFoundError, killing the checker mid-scan."""
        old = self.tmp / 'archlinux-2024.01.01-x86_64.iso'
        old.symlink_to('no-such-target.iso')
        updates = self._run(status='archlinux-2025.06.01-x86_64.iso')
        self.assertNotIn('STALE:archlinux-2024.01.01-x86_64.iso', updates)

    def test_stale_file_disappearing_during_the_scan_is_skipped(self):
        path = MagicMock()
        path.name = 'archlinux-2024.01.01-x86_64.iso'
        path.exists.return_value = True
        path.stat.side_effect = FileNotFoundError(2, 'removed concurrently')
        with patch.object(Path, 'glob', return_value=[path]):
            updates = self._run(status='archlinux-2025.06.01-x86_64.iso')
        self.assertEqual(updates, set())


# CachyChecker

CACHY_PAGE = (
    'torrent_url&quot;:[0,&quot;https://cdn.cachyos.org/ISO/241201/'
    'cachyos-kde-linux-241201.torrent&quot;\n'
    'torrent_url&quot;:[0,&quot;https://cdn.cachyos.org/ISO/241201/'
    'cachyos-gnome-linux-241201.torrent&quot;\n'
)

CACHY_ISOS = ['cachyos-kde-linux-241201.iso', 'cachyos-gnome-linux-241201.iso']


class TestCachyChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, status='', page=CACHY_PAGE):
        c = make_checker(nt.CachyChecker, self.tmp, known_torrents=status)
        c.fetch = fake_fetch_fn(c, page)
        c.check()
        return c.updates

    def test_new_release_alerts(self):
        self.assertEqual(self._run(), {f'NEW:{iso}' for iso in CACHY_ISOS})

    def test_no_alert_when_in_status(self):
        self.assertEqual(self._run(status=' '.join(CACHY_ISOS)), set())

    def test_stale_iso_alerted(self):
        old = self.tmp / 'cachyos-kde-linux-231101.iso'
        old.write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(CACHY_ISOS))
        self.assertIn('STALE:cachyos-kde-linux-231101.iso', updates)

    def test_malformed_page_alerts(self):
        updates = self._run(page='<html>no torrents here</html>')
        self.assertIn('MALFORMED:cachyos.org', updates)

    def test_missing_edition_is_named_with_its_own_date(self):
        """Editions are released on their own dates. The alert used to have
        the newest date on the page, so with desktop mirrored and handheld
        missing, it named a release that was already there."""
        desktop = 'cachyos-desktop-linux-261123.iso'
        handheld = 'cachyos-handheld-linux-260628.iso'
        page = ''.join(
            'torrent_url&quot;:[0,&quot;https://cdn.cachyos.org/ISO/'
            f'{iso.removesuffix(".iso")}.torrent&quot;\n' for iso in (desktop, handheld))
        for have, missing in ((desktop, handheld), (handheld, desktop)):
            with self.subTest(missing=missing):
                self.assertEqual(self._run(status=have, page=page), {f'NEW:{missing}'})

    def test_unparseable_edition_name_alerts_malformed_and_still_names_it(self):
        """A compound edition name with an internal hyphen (e.g. a
        hypothetical 'desktop-gnome' spin) is captured fine by the
        torrent_url regex ([^&]+, any non-& char), but isn't of the usual
        form with a single-segment edition and a date. Flag that the naming
        has changed, and still say which file is missing."""
        page = (
            'torrent_url&quot;:[0,&quot;https://cdn.cachyos.org/ISO/241201/'
            'cachyos-desktop-gnome-linux-241201.torrent&quot;\n'
        )
        self.assertEqual(self._run(page=page), {
            'MALFORMED:cachyos.org', 'NEW:cachyos-desktop-gnome-linux-241201.iso'})

    def test_unparseable_edition_name_still_catches_orphan(self):
        """The MALFORMED guard above must not throw away detection it
        doesn't need to sacrifice: upstream_isos itself parsed fine (real
        filenames), only their form is unusual, so a
        genuinely orphaned local file for that same edition should still
        be caught -- alongside the MALFORMED signal, not instead of it."""
        page = (
            'torrent_url&quot;:[0,&quot;https://cdn.cachyos.org/ISO/241201/'
            'cachyos-desktop-gnome-linux-241201.torrent&quot;\n'
        )
        local = self.tmp / 'cachyos-desktop-gnome-linux-241201.iso'
        local.write_bytes(b'x' * 100)
        updates = self._run(page=page)  # empty status -> nothing known to transmission
        self.assertEqual(
            updates,
            {'MALFORMED:cachyos.org', 'ORPHAN:cachyos-desktop-gnome-linux-241201.iso'},
        )

    def test_zero_byte_stale_not_alerted(self):
        old = self.tmp / 'cachyos-kde-linux-231101.iso'
        old.write_bytes(b'')
        updates = self._run(status=' '.join(CACHY_ISOS))
        self.assertNotIn('STALE:cachyos-kde-linux-231101.iso', updates)

    def test_broken_symlink_stale_not_alerted(self):
        """A dangling symlink is skipped like a zero-byte file: glob()
        returns it, but stat() would follow the missing target and raise
        FileNotFoundError, killing the checker mid-scan."""
        old = self.tmp / 'cachyos-kde-linux-231101.iso'
        old.symlink_to('no-such-target.iso')
        updates = self._run(status=' '.join(CACHY_ISOS))
        self.assertNotIn('STALE:cachyos-kde-linux-231101.iso', updates)


# UbuntuChecker

# The tracker_index format uses bare >NAME< spans; HTML line breaks have
# no bearing on whether a filename is stable or a prerelease.
UBUNTU_PAGE = (
    '<td>ubuntu-24.04-desktop-amd64.iso</td>\n'
    '<td>ubuntu-24.04-live-server-amd64.iso</td>\n'
    '<td>ubuntu-22.04.4-desktop-amd64.iso</td>\n'
    '<td>ubuntu-24.10-beta-amd64.iso</td>\n'
    '<td>ubuntu-24.10-snapshot-amd64.iso</td>\n'
)

UBUNTU_ISOS = [
    'ubuntu-24.04-desktop-amd64.iso',
    'ubuntu-24.04-live-server-amd64.iso',
    'ubuntu-22.04.4-desktop-amd64.iso',
]

# Minimal version of Canonical's support-schedule page (ubuntu.com/project/
# docs/release-team/list-of-releases/), carrying the four table headers
# _eol_lines() keys on and only the rows the tests need. Dates are the real
# ones, interpreted relative to UBUNTU_FROZEN_NOW below, so the assertions
# hold regardless of when the suite runs:
#   26.04 - active in every mode (standard support runs to May 2031)
#   20.04 - standard ended May 2025, ESM runs to Apr 2030
#   16.04 - standard and ESM over, legacy add-on runs to Apr 2031
#   12.04 - past every tier (ESM ended Apr 2019)
#   24.10 - interim; 9-month standard support ended Jul 2025
UBUNTU_SCHEDULE_PAGE = (
    '<table>'
    '<tr><th>Version</th><th>Code name</th><th>Docs</th><th>Release</th>'
    '<th>End of Standard Support</th><th>End of Life</th></tr>'
    '<tr><td>Ubuntu 26.04 LTS</td><td>Resolute Raccoon</td><td>Release notes</td>'
    '<td>Apr 23, 2026</td><td>May 2031</td><td>Apr 2041</td></tr>'
    '<tr><td>Ubuntu 20.04 LTS</td><td>Focal Fossa</td><td>Release notes</td>'
    '<td>Apr 23, 2020</td><td>May 2025</td><td>Apr 2035</td></tr>'
    '<tr><td>Ubuntu 16.04 LTS</td><td>Xenial Xerus</td><td>Release notes</td>'
    '<td>Apr 21, 2016</td><td>Apr 2021</td><td>Apr 2031</td></tr>'
    '</table>'
    '<table>'
    '<tr><th>Version</th><th>Detailed ESM coverage</th><th>Start of ESM</th>'
    '<th># of years</th><th>End of Life</th></tr>'
    '<tr><td>Ubuntu 20.04 ESM</td><td>SecurityTeam/ESM/20.04</td><td>Jun 2025</td>'
    '<td>5 years</td><td>Apr 2030</td></tr>'
    '<tr><td>Ubuntu 16.04 ESM</td><td>SecurityTeam/ESM/16.04</td><td>Apr 2021</td>'
    '<td>5 years</td><td>Apr 2026</td></tr>'
    '<tr><td>Ubuntu 12.04 ESM</td><td>SecurityTeam/ESM/12.04</td><td>Apr 28, 2017</td>'
    '<td>2 years</td><td>Apr 2019</td></tr>'
    '</table>'
    '<table>'
    '<tr><th>Version</th><th>Detailed Legacy coverage</th><th>Start of Legacy</th>'
    '<th># of years</th><th>End of Life</th></tr>'
    '<tr><td>Ubuntu 16.04 ESM</td><td>SecurityTeam/ESM/16.04</td><td>Apr 2026</td>'
    '<td>5 years</td><td>Apr 2031</td></tr>'
    '</table>'
    '<table>'
    '<tr><th>Version</th><th>Code name</th><th>Docs</th><th>Release</th>'
    '<th>End of Life</th></tr>'
    '<tr><td>Ubuntu 24.10</td><td>Orchid Ocelot</td><td>Release notes</td>'
    '<td>Oct 10, 2024</td><td>Jul 2025</td></tr>'
    '<tr><td>Ubuntu 12.04 LTS</td><td>Precise Pangolin</td><td>Release Notes</td>'
    '<td>Apr 26, 2012</td><td>Apr 28, 2017</td></tr>'
    '</table>'
)


# UBUNTU_SCHEDULE_PAGE plus a PAST-table row for 25.10 (released Oct
# 2025, standard support -- an interim's only tier -- ending Jul 2026),
# for the cache tests that need a line whose EOL falls between two
# pinned clocks: active at (2026, 6), past EOL at UBUNTU_FROZEN_NOW
# (2026, 8). Appended to the last table (PAST, identified by its "Code
# name" + "End of Life" header rather than its position), so the shared
# fixture above stays untouched for every pre-existing test.
SCHEDULE_WITH_2510 = UBUNTU_SCHEDULE_PAGE[:-len('</table>')] + (
    '<tr><td>Ubuntu 25.10</td><td>Quest Quokka</td><td>Release notes</td>'
    '<td>Oct 2025</td><td>Jul 2026</td></tr>'
    '</table>'
)


# Frozen (year, month) "today" for every date-sensitive Ubuntu test: all
# fixture dates above were chosen relative to this instant, so the suite
# no longer silently rots as real-world expirations pass.
#
# COUPLED TO THE FIXTURE DATES ABOVE. Do not bump this constant without
# re-checking every future-dated fixture it must outrun:
#   20.04 ESM end          Apr 2030  (governs test_esm_mode_drops_line_past_esm_end)
#   16.04 legacy end       Apr 2031  (governs test_esm_active_line_not_dropped_in_hard_mode)
#   26.04 standard end     May 2031  (governs test_standard_mode_drops_line_past_standard_end)
#   20.04 LTS End of Life  Apr 2035  (governs the two grouped-STALE tests, hard mode)
#   26.04 End of Life      Apr 2041  (governs test_eol_line_not_alerted)
UBUNTU_FROZEN_NOW = (2026, 8)


class TestUbuntuChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Fresh EOL-schedule cache path per test: no cache leaks between
        # tests, so tests premised on "no cached schedule exists" (the
        # fail-open ones) keep holding on their first run.
        self.eol_cache = self.tmp / 'ubuntu-eol.json'

    def _run(self, status='', page=UBUNTU_PAGE, schedule=UBUNTU_SCHEDULE_PAGE,
             now=None):
        c = make_checker(nt.UbuntuChecker, self.tmp, known_torrents=status)
        # Redirect the cache off the real config dir: unit tests must
        # never read or write the host's ubuntu-eol.json.
        c._eol_cache_path = self.eol_cache
        # check() fetches twice: tracker page, then the support schedule.
        c.fetch = fake_fetch_seq(c, [page, schedule])
        if now is not None:
            # Pin the clock for this run: the instance attribute shadows
            # the bound method, so check()'s self._eol_lines() sees it.
            c._eol_lines = functools.partial(
                nt.UbuntuChecker._eol_lines, c, now=now)
        c.check()
        return c.updates

    def _lost(self, what):
        """The alert for a page that has less support than the cache."""
        return (f'MALFORMED:Ubuntu-EOL: {what}. An old copy of the page can cause '
                f'this. If it lasts and is right, delete {self.eol_cache}')

    def test_eol_line_not_alerted(self):
        """A line past the end of every support tier (12.04 in the
        fixture) is dropped before alerting: its unmirrored point release
        must not raise NEW:Ubuntu-VER, while a still-active line (26.04)
        must."""
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page, now=UBUNTU_FROZEN_NOW)
        self.assertIn('NEW:Ubuntu-26.04', updates)
        self.assertNotIn('NEW:Ubuntu-12.04.5', updates)
        self.assertNotIn('MALFORMED:Ubuntu-EOL', updates)

    def test_esm_active_line_not_dropped_in_hard_mode(self):
        """'hard' mode (the default) only drops a line once every tier,
        including the paid ESM/legacy add-ons, has ended. In the fixture
        16.04's standard support and ESM are over but its legacy add-on
        runs to Apr 2031, so it must stay tracked."""
        page = ('<td>ubuntu-16.04.7-desktop-amd64.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page, now=UBUNTU_FROZEN_NOW)
        self.assertIn('NEW:Ubuntu-16.04.7', updates)
        self.assertIn('NEW:Ubuntu-26.04', updates)

    def test_standard_mode_drops_line_past_standard_end(self):
        """'standard' mode drops 20.04 (standard support ended May 2025 in
        the fixture) even though its ESM runs to Apr 2030."""
        nt.UbuntuChecker._EOL_MODE = 'standard'
        self.addCleanup(setattr, nt.UbuntuChecker, '_EOL_MODE', 'hard')
        page = ('<td>ubuntu-20.04.6-desktop-amd64.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page, now=UBUNTU_FROZEN_NOW)
        self.assertIn('NEW:Ubuntu-26.04', updates)
        self.assertNotIn('NEW:Ubuntu-20.04.6', updates)

    def test_esm_mode_drops_an_interim_listed_among_the_current_releases(self):
        """The first table has every current release, so also the interim
        one. Counting that as LTS would keep it waiting for an ESM end that
        never comes. Caches saved before this was noticed do count it."""
        nt.UbuntuChecker._EOL_MODE = 'esm'
        self.addCleanup(setattr, nt.UbuntuChecker, '_EOL_MODE', 'hard')
        page = ('<td>ubuntu-26.10-desktop-amd64.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        lts_row = '<tr><td>Ubuntu 26.04 LTS</td>'
        schedule = UBUNTU_SCHEDULE_PAGE.replace(
            lts_row, '<tr><td>Ubuntu 26.10</td><td>Stonking Stingray</td><td>Release notes</td>'
                     '<td>Oct 15, 2026</td><td>Jul 2027</td><td>Jul 2027</td></tr>' + lts_row)
        self.assertNotEqual(schedule, UBUNTU_SCHEDULE_PAGE)
        for old_cache in (False, True):
            for now, expected in (((2027, 7), {'NEW:Ubuntu-26.10', 'NEW:Ubuntu-26.04'}),
                                  ((2027, 8), {'NEW:Ubuntu-26.04'})):
                with self.subTest(old_cache=old_cache, now=now):
                    self.eol_cache.unlink(missing_ok=True)
                    if old_cache:
                        c = make_checker(nt.UbuntuChecker, self.tmp)
                        c._page = schedule
                        data = c._parse_schedule()
                        c._eol_cache_save(data._replace(lts_lines=data.lts_lines | {'26.10'}))
                    self.assertEqual(self._run(page=page, schedule=schedule, now=now),
                                     expected | {'MISSING:*buntu*.iso'})
                    # 26.04 is LTS without having reached its ESM period.
                    self.assertEqual(json.loads(self.eol_cache.read_text())['lts_lines'],
                                     ['12.04', '16.04', '20.04', '26.04'])

    def test_esm_mode_drops_line_past_esm_end(self):
        """'esm' mode drops 16.04 (ESM ended Apr 2026 in the fixture) but
        keeps 20.04 (ESM to Apr 2030); the interim 24.10 never gets ESM
        and is dropped at its 9-month standard end (Jul 2025)."""
        nt.UbuntuChecker._EOL_MODE = 'esm'
        self.addCleanup(setattr, nt.UbuntuChecker, '_EOL_MODE', 'hard')
        page = ('<td>ubuntu-16.04.7-desktop-amd64.iso</td>\n'
                '<td>ubuntu-20.04.6-desktop-amd64.iso</td>\n'
                '<td>ubuntu-24.10-desktop-amd64.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page, now=UBUNTU_FROZEN_NOW)
        self.assertIn('NEW:Ubuntu-20.04.6', updates)
        self.assertIn('NEW:Ubuntu-26.04', updates)
        self.assertNotIn('NEW:Ubuntu-16.04.7', updates)
        self.assertNotIn('NEW:Ubuntu-24.10', updates)

    def test_schedule_fetch_failure_tracks_everything(self):
        """When the schedule page can't be fetched — and no cached
        schedule exists yet (fresh tmp in setUp, so this is the first-run
        case) — the checker fails open: EOL lines are tracked exactly as
        if the filter didn't exist."""
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        c = make_checker(nt.UbuntuChecker, self.tmp)
        c._eol_cache_path = self.eol_cache

        def _fetch(url, name):
            if name == 'Ubuntu-EOL':
                return False
            c._page = page + _PAD
            return True

        c.fetch = _fetch
        c.check()
        self.assertIn('NEW:Ubuntu-12.04.5', c.updates)
        self.assertIn('NEW:Ubuntu-26.04', c.updates)

    def test_malformed_schedule_alerts_and_fails_open(self):
        """A schedule page with no parseable tables alerts
        MALFORMED:Ubuntu-EOL and fails open rather than silently disabling
        the filter."""
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page,
                            schedule='<html><body>no tables here</body></html>')
        self.assertIn('MALFORMED:Ubuntu-EOL', updates)
        self.assertIn('NEW:Ubuntu-12.04.5', updates)
        self.assertIn('NEW:Ubuntu-26.04', updates)

    def test_all_lines_eol_fails_open(self):
        """If the schedule data ever marked every tracked line EOL -- only
        possible with corrupt data, since the current release is never
        EOL -- the checker must track everything rather than go silent."""
        page = '<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
        updates = self._run(page=page, now=UBUNTU_FROZEN_NOW)
        self.assertIn('NEW:Ubuntu-12.04.5', updates)

    def test_all_eol_fallback_also_disables_local_eol_classification(self):
        old = 'ubuntu-24.04-desktop-amd64.iso'
        (self.tmp / old).write_bytes(b'x')
        page = '<td>ubuntu-24.04.1-desktop-amd64.iso</td>'
        for _ in range(2):
            c = make_checker(nt.UbuntuChecker, self.tmp, old)
            c.fetch = fake_fetch_fn(c, page)
            c._eol_lines = lambda: {'24.04'}
            c.check()
            self.assertEqual(c.updates, {'MALFORMED:Ubuntu-EOL',
                                        'NEW:Ubuntu-24.04.1', 'STALE:Ubuntu-24.04'})

    def test_off_mode_never_fetches_schedule(self):
        """'off' mode must not even fetch the schedule page."""
        nt.UbuntuChecker._EOL_MODE = 'off'
        self.addCleanup(setattr, nt.UbuntuChecker, '_EOL_MODE', 'hard')
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        c = make_checker(nt.UbuntuChecker, self.tmp)
        c._eol_cache_path = self.eol_cache
        fetched = []

        def _fetch(url, name):
            fetched.append(name)
            c._page = page + _PAD
            return True

        c.fetch = _fetch
        c.check()
        self.assertEqual(fetched, ['Ubuntu'])
        self.assertIn('NEW:Ubuntu-12.04.5', c.updates)

    def test_local_eol_line_files_alert_grouped(self):
        """Canonical keeps past-EOL ISOs on the tracker, so local files
        for a past-EOL line (12.04 in the fixture) are in upstream_set and
        the stale scan's skip hid them entirely. They must surface as one
        grouped EOL:Ubuntu-X.Y per line instead -- here both local 12.04.5
        files collapse into a single alert while the active, fully-mirrored
        24.04 line stays silent."""
        page = ('<td>ubuntu-12.04.5-dvd-amd64.iso</td>\n'
                '<td>ubuntu-12.04.5-dvd-i386.iso</td>\n'
                '<td>ubuntu-24.04-desktop-amd64.iso</td>\n')
        for name in ('ubuntu-12.04.5-dvd-amd64.iso',
                     'ubuntu-12.04.5-dvd-i386.iso',
                     'ubuntu-24.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(page=page,
                            status='ubuntu-12.04.5-dvd-amd64.iso '
                                   'ubuntu-12.04.5-dvd-i386.iso '
                                   'ubuntu-24.04-desktop-amd64.iso',
                            now=UBUNTU_FROZEN_NOW)
        self.assertEqual(updates, {'EOL:Ubuntu-12.04'})

    def test_local_eol_line_files_not_flagged_when_schedule_unavailable(self):
        """Without a valid schedule or cache, report the outage but do not
        incorrectly classify existing mirrored ISOs as EOL."""
        page = ('<td>ubuntu-12.04.5-dvd-amd64.iso</td>\n'
                '<td>ubuntu-24.04-desktop-amd64.iso</td>\n')
        for name in ('ubuntu-12.04.5-dvd-amd64.iso',
                     'ubuntu-24.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        c = make_checker(nt.UbuntuChecker, self.tmp,
                         known_torrents='ubuntu-12.04.5-dvd-amd64.iso '
                                        'ubuntu-24.04-desktop-amd64.iso')
        c._eol_cache_path = self.eol_cache

        def _fetch(url, name):
            if name == 'Ubuntu-EOL':
                return False
            c._page = page + _PAD
            return True

        c.fetch = _fetch
        c.check()
        self.assertEqual(c.updates, {
            'DOWN:Ubuntu-EOL (ubuntu.com): fetch failed; no usable cached schedule'
        })

    def test_local_eol_line_files_not_flagged_in_off_mode(self):
        """'off' mode disables the filter entirely: past-EOL local files
        that are still on the tracker raise nothing."""
        nt.UbuntuChecker._EOL_MODE = 'off'
        self.addCleanup(setattr, nt.UbuntuChecker, '_EOL_MODE', 'hard')
        page = ('<td>ubuntu-12.04.5-dvd-amd64.iso</td>\n'
                '<td>ubuntu-24.04-desktop-amd64.iso</td>\n')
        for name in ('ubuntu-12.04.5-dvd-amd64.iso',
                     'ubuntu-24.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(page=page,
                            status='ubuntu-12.04.5-dvd-amd64.iso '
                                   'ubuntu-24.04-desktop-amd64.iso')
        self.assertEqual(updates, set())

    def test_local_eol_line_file_off_tracker_alerts_eol_not_stale(self):
        """If Canonical has also removed a past-EOL line from the tracker,
        the local file is subsumed into EOL:Ubuntu-X.Y rather than reported
        as STALE -- same action (delete the files), one fewer alert."""
        page = '<td>ubuntu-24.04-desktop-amd64.iso</td>\n'
        for name in ('ubuntu-12.04.5-dvd-amd64.iso',
                     'ubuntu-24.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(page=page,
                            status='ubuntu-12.04.5-dvd-amd64.iso '
                                   'ubuntu-24.04-desktop-amd64.iso',
                            now=UBUNTU_FROZEN_NOW)
        self.assertEqual(updates, {'EOL:Ubuntu-12.04'})

    def test_new_release_grouped_per_line_when_nothing_local(self):
        """Ubuntu runs multiple release lines at once (an LTS plus the
        current interim release) — each line's current point release gets
        its own grouped NEW:Ubuntu-VER, not a NEW: per file."""
        updates = self._run()
        self.assertIn('NEW:Ubuntu-24.04', updates)
        self.assertIn('NEW:Ubuntu-22.04.4', updates)
        self.assertFalse(
            any(u.startswith('NEW:') and u not in ('NEW:Ubuntu-24.04', 'NEW:Ubuntu-22.04.4')
                for u in updates),
            f'Unexpected per-file NEW: alert in: {updates}',
        )

    def test_beta_and_snapshot_filtered(self):
        """Beta and snapshot ISOs must not produce alerts. One that leaked
        would alert as its version, at a time when that is supported."""
        stable = '<td>ubuntu-24.04-desktop-amd64.iso</td>\n'
        for name in ('ubuntu-24.10-beta-amd64.iso', 'ubuntu-24.10-snapshot1-amd64.iso',
                     'ubuntu-24.10-Beta-amd64.iso'):
            with self.subTest(name=name):
                self.assertEqual(self._run(page=f'{stable}<td>{name}</td>\n', now=(2025, 1)),
                                 {'MISSING:*buntu*.iso', 'NEW:Ubuntu-24.04'})

    def test_minified_tracker_keeps_stable_entries_next_to_prereleases(self):
        for iso in UBUNTU_ISOS:
            (self.tmp / iso).write_bytes(b'x')
        updates = self._run(status=' '.join(UBUNTU_ISOS),
                            page=UBUNTU_PAGE.replace('\n', ''))
        self.assertEqual(updates, set())

    def test_beta_text_elsewhere_on_the_line_does_not_hide_a_stable_iso(self):
        page = '<td>ubuntu-26.04-desktop-amd64.iso</td><td>beta information</td>'
        updates = self._run(page=page, now=UBUNTU_FROZEN_NOW)
        self.assertIn('NEW:Ubuntu-26.04', updates)
        self.assertNotIn('MALFORMED:Ubuntu-Tracker', updates)

    def test_tracker_whitespace_around_names_does_not_change_known_iso_matches(self):
        for name in UBUNTU_ISOS:
            (self.tmp / name).write_bytes(b'x')
        names = UBUNTU_ISOS + ['ubuntu-24.10-beta-amd64.iso']
        for before, after in (('', ' '), (' \n\t', '\n\t'), ('\t', ''), ('\r\n', '\r\n')):
            with self.subTest(before=before, after=after):
                page = '<table><tr>' + ''.join(
                    f'<td><a href="download">{before}{name}{after}</a></td>'
                    for name in names) + '</tr></table>'
                self.assertEqual(self._run(status=' '.join(UBUNTU_ISOS), page=page,
                                           now=UBUNTU_FROZEN_NOW), set())

    def test_tracker_whitespace_preserves_per_file_new_and_orphan_names(self):
        desktop = 'ubuntu-24.04-desktop-amd64.iso'
        server = 'ubuntu-24.04-live-server-amd64.iso'
        (self.tmp / desktop).write_bytes(b'x')
        page = (f'<td>\n {desktop}\t </td><td> {server}\n</td>'
                '<td> ubuntu-24.10-beta-amd64.iso \n</td>')
        self.assertEqual(self._run(page=page, now=UBUNTU_FROZEN_NOW), {
            'ORPHAN:' + desktop, 'NEW:' + server})

    def test_no_alert_when_current_versions_fully_present(self):
        for name in UBUNTU_ISOS:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(UBUNTU_ISOS))
        self.assertEqual(updates, set())

    def test_independent_lines_dont_cross_contaminate(self):
        """A point-release bump within one line must not affect a
        different, still-current line — the reason Ubuntu can't group
        around one global 'current version' the way Debian/Mint can."""
        for name in ('ubuntu-24.04-desktop-amd64.iso', 'ubuntu-24.04-live-server-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        (self.tmp / 'ubuntu-22.04.3-desktop-amd64.iso').write_bytes(b'x' * 100)
        status = 'ubuntu-24.04-desktop-amd64.iso ubuntu-24.04-live-server-amd64.iso'
        updates = self._run(status=status)
        # The 22.04 line's bump (.3 on disk -> .4 current on the tracker) surfaces, grouped
        self.assertEqual(updates, {'NEW:Ubuntu-22.04.4', 'STALE:Ubuntu-22.04.3'})
        # Critically: the fully-current, unrelated 24.04 line is untouched
        self.assertFalse(any('24.04' in u for u in updates), f'24.04 leaked in: {updates}')

    def test_missing_file_within_current_version_alerts_individually(self):
        """Once mirroring for a line's current release has started, a file
        that's still missing alerts by name instead of waiting on the group."""
        (self.tmp / 'ubuntu-24.04-desktop-amd64.iso').write_bytes(b'x' * 100)
        updates = self._run(status='ubuntu-24.04-desktop-amd64.iso')
        # live-server (24.04) is still missing; the untouched 22.04 line also
        # has nothing local yet, so it gets its own grouped alert
        self.assertEqual(updates, {'NEW:ubuntu-24.04-live-server-amd64.iso', 'NEW:Ubuntu-22.04.4'})

    def test_orphan_within_current_version_alerts(self):
        for name in UBUNTU_ISOS:
            (self.tmp / name).write_bytes(b'x' * 100)
        # live-server exists on disk but isn't tracked by transmission
        status = 'ubuntu-24.04-desktop-amd64.iso ubuntu-22.04.4-desktop-amd64.iso'
        updates = self._run(status=status)
        self.assertEqual(updates, {'ORPHAN:ubuntu-24.04-live-server-amd64.iso'})

    def test_stale_release_grouped_not_per_file(self):
        """An old line no longer on the tracker collapses to one
        STALE:Ubuntu-VER instead of one per leftover flavor."""
        for name in ('ubuntu-20.04-desktop-amd64.iso', 'kubuntu-20.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        for name in UBUNTU_ISOS:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(UBUNTU_ISOS),
                            now=UBUNTU_FROZEN_NOW)
        self.assertEqual(updates, {'STALE:Ubuntu-20.04'})

    def test_stale_same_version_file_alerts_individually(self):
        for name in UBUNTU_ISOS:
            (self.tmp / name).write_bytes(b'x' * 100)
        (self.tmp / 'ubuntu-24.04-oldvariant-amd64.iso').write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(UBUNTU_ISOS))
        self.assertEqual(updates, {'STALE:ubuntu-24.04-oldvariant-amd64.iso'})

    def test_no_local_isos_alerts_missing(self):
        # ISOs in status but none on disk
        updates = self._run(status=' '.join(UBUNTU_ISOS))
        self.assertEqual(
            updates,
            {'MISSING:*buntu*.iso', 'NEW:Ubuntu-24.04', 'NEW:Ubuntu-22.04.4'},
        )

    def test_kubuntu_matches_glob(self):
        """*buntu* glob catches Kubuntu; its presence should suppress MISSING."""
        p = self.tmp / 'kubuntu-24.04-desktop-amd64.iso'
        p.write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(UBUNTU_ISOS))
        self.assertNotIn('MISSING:*buntu*.iso', updates)

    def test_current_version_kubuntu_tracked_like_plain_ubuntu(self):
        """torrent.ubuntu.com tracks all official flavors, not just plain
        ubuntu-*.iso -- confirmed directly against the live tracker_index,
        which lists kubuntu, xubuntu, lubuntu, edubuntu, ubuntu-mate, and
        others alongside plain ubuntu. A prior fix here assumed the tracker
        was Ubuntu-only and special-cased plain ubuntu-*.iso in the per-file
        STALE branch; that assumption was wrong and silently suppressed
        legitimate STALE alerts for any other flavor genuinely dropped from
        the tracker (see test_dropped_flavor_file_still_alerts_stale below).
        This test locks in the corrected behavior: a current-version Kubuntu
        file that IS present upstream is recognized as known, same as any
        plain ubuntu file would be."""
        page = (
            '<td>ubuntu-24.04-desktop-amd64.iso</td>\n'
            '<td>kubuntu-24.04-desktop-amd64.iso</td>\n'
        )
        status = 'ubuntu-24.04-desktop-amd64.iso kubuntu-24.04-desktop-amd64.iso'
        for name in ('ubuntu-24.04-desktop-amd64.iso', 'kubuntu-24.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=status, page=page)
        self.assertEqual(updates, set())

    def test_dropped_flavor_file_still_alerts_stale(self):
        """A current-version flavor file (Kubuntu here) that has genuinely
        been dropped from the tracker -- absent from upstream_isos on this
        scrape, unlike its still-tracked plain-ubuntu sibling -- must still
        alert STALE individually, exactly like a plain ubuntu-*.iso file
        would in the same situation. This is the real-world scenario the
        prior fix's 'skip anything not prefixed ubuntu-' logic got wrong."""
        page = '<td>ubuntu-24.04-desktop-amd64.iso</td>\n'
        status = 'ubuntu-24.04-desktop-amd64.iso kubuntu-24.04-desktop-amd64.iso'
        for name in ('ubuntu-24.04-desktop-amd64.iso', 'kubuntu-24.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=status, page=page)
        self.assertIn('STALE:kubuntu-24.04-desktop-amd64.iso', updates)

    def test_old_version_kubuntu_still_grouped_stale(self):
        """A non-current-version Kubuntu file should still be swept into the
        grouped STALE:Ubuntu-VER alert alongside its plain-ubuntu sibling."""
        for name in ('ubuntu-20.04-desktop-amd64.iso', 'kubuntu-20.04-desktop-amd64.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        for name in UBUNTU_ISOS:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(UBUNTU_ISOS),
                            now=UBUNTU_FROZEN_NOW)
        self.assertEqual(updates, {'STALE:Ubuntu-20.04'})

    # 2026-09 incident fixtures: Canonical shipped 24.04.5.1 as a
    # desktop-only bugfix release — the tracker pruned
    # ubuntu-24.04.5-desktop-amd64.iso in its place while every other
    # 24.04.5 artifact (live-server, flavors) stayed listed and current.
    # PAGE mirrors that live shape; the pruned desktop ISO is what the
    # per-artifact currency model must flag precisely.
    POINT_RELEASE_PAGE = (
        '<td>ubuntu-24.04.5-desktop-arm64.iso</td>\n'
        '<td>ubuntu-24.04.5-live-server-amd64.iso</td>\n'
        '<td>ubuntu-24.04.5-live-server-s390x.iso</td>\n'
        '<td>kubuntu-24.04.5-desktop-amd64.iso</td>\n'
        '<td>ubuntu-24.04.5.1-desktop-amd64.iso</td>\n'
    )
    POINT_RELEASE_ISOS = [
        'ubuntu-24.04.5-desktop-arm64.iso',
        'ubuntu-24.04.5-live-server-amd64.iso',
        'ubuntu-24.04.5-live-server-s390x.iso',
        'kubuntu-24.04.5-desktop-amd64.iso',
        'ubuntu-24.04.5.1-desktop-amd64.iso',
    ]

    def test_artifact_specific_point_release_flags_only_dropped_file(self):
        """The 24.04.5.1 incident end to end: the mirror holds every
        tracker ISO plus the pruned 24.04.5 desktop-amd64. That file
        must alert by name — not drag the whole 24.04.5 point release
        into a grouped STALE:Ubuntu-24.04.5, which the old one-version-
        per-line model fired because 24.04.5.1 was the line's max.
        The still-current 24.04.5 siblings stay silent."""
        local = self.POINT_RELEASE_ISOS + ['ubuntu-24.04.5-desktop-amd64.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local),
                            page=self.POINT_RELEASE_PAGE)
        self.assertNotIn('STALE:Ubuntu-24.04.5', updates)
        self.assertEqual(updates, {'STALE:ubuntu-24.04.5-desktop-amd64.iso'})

    def test_artifact_specific_point_release_alerts_new_version_only(self):
        """Same tracker state, mirror has the 24.04.5 artifacts but not
        the new 24.04.5.1 desktop ISO: exactly one grouped alert, for
        the new version. The still-current 24.04.5 version must not be
        re-alerted as NEW (it has local ISOs, and its tracker ISOs are
        all mirrored)."""
        local = [n for n in self.POINT_RELEASE_ISOS
                 if n != 'ubuntu-24.04.5.1-desktop-amd64.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local),
                            page=self.POINT_RELEASE_PAGE)
        self.assertEqual(updates, {'NEW:Ubuntu-24.04.5.1'})

    def test_fully_superseded_version_still_grouped_stale(self):
        """Grouped STALE:Ubuntu-VER is reserved for a version current for
        no artifact: once Canonical prunes the last remaining 24.04.4
        ISOs too, leftover local 24.04.4 files collapse to one grouped
        alert (pre-existing behavior the per-artifact model must keep —
        a fully superseded version is as stale as a dropped line)."""
        page = ('<td>ubuntu-24.04.5-live-server-amd64.iso</td>\n'
                '<td>ubuntu-24.04.5.1-desktop-amd64.iso</td>\n')
        local = ('ubuntu-24.04.4-desktop-amd64.iso '
                 'kubuntu-24.04.4-desktop-amd64.iso '
                 'ubuntu-24.04.5-live-server-amd64.iso '
                 'ubuntu-24.04.5.1-desktop-amd64.iso').split()
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local), page=page)
        self.assertEqual(updates, {'STALE:Ubuntu-24.04.4'})

    def test_version_current_for_one_artifact_only(self):
        """Live-tracker shape (2026-09): the arm64/ppc64el/riscv64
        live-server builds were never cut for 24.04.5, so that
        artifact's current version is still 24.04.4 while amd64 is at
        24.04.5. 24.04.4 therefore counts as a current version: a
        mirror with no 24.04.4 ISOs gets one grouped NEW:Ubuntu-24.04.4
        (the only surface for those current-but-unmirrored artifacts —
        the per-file NEW branch runs only for versions that have local
        files), and a mirror that has the still-listed arm64 live-server
        stays silent for it."""
        page = ('<td>ubuntu-24.04.4-live-server-arm64.iso</td>\n'
                '<td>ubuntu-24.04.5-live-server-amd64.iso</td>\n'
                '<td>ubuntu-24.04.5.1-desktop-amd64.iso</td>\n')
        local = ['ubuntu-24.04.5-live-server-amd64.iso',
                 'ubuntu-24.04.5.1-desktop-amd64.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local), page=page)
        self.assertEqual(updates, {'NEW:Ubuntu-24.04.4'})

        # Mirroring the still-listed 24.04.4 arm64 live-server clears it.
        arm64 = 'ubuntu-24.04.4-live-server-arm64.iso'
        (self.tmp / arm64).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local + [arm64]), page=page)
        self.assertEqual(updates, set())

    # Overlap fixtures (2026-09 live-tracker shape): Canonical keeps
    # superseded point releases listed for a while, so a mirror can
    # accidentally hold two revisions of the same artifact at once.
    # 26.04.1 was never cut for the arm64 live-server, which is what
    # keeps 26.04 current for that one artifact.
    OVERLAP_PAGE = (
        '<td>ubuntu-26.04-desktop-amd64.iso</td>\n'
        '<td>ubuntu-26.04.1-desktop-amd64.iso</td>\n'
        '<td>ubuntu-26.04-live-server-arm64.iso</td>\n'
    )
    OVERLAP_ISOS = [
        'ubuntu-26.04-desktop-amd64.iso',
        'ubuntu-26.04.1-desktop-amd64.iso',
        'ubuntu-26.04-live-server-arm64.iso',
    ]

    def test_older_listed_revision_on_disk_alerts_per_file_stale(self):
        """Accidental on-disk duplicate while the version is still current
        elsewhere: the mirror holds both revisions of desktop-amd64. The
        older one must alert by name — not as a grouped STALE:Ubuntu-26.04
        (which would falsely claim the whole 26.04 point release is dead,
        while 26.04 remains the newest listed for the arm64 live-server
        it was never superseded on) — and the still-current arm64
        live-server stays silent."""
        for name in self.OVERLAP_ISOS:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(self.OVERLAP_ISOS),
                            page=self.OVERLAP_PAGE)
        self.assertNotIn('STALE:Ubuntu-26.04', updates)
        self.assertEqual(
            updates, {'STALE:ubuntu-26.04-desktop-amd64.iso'})

    def test_older_listed_revision_never_a_new_target(self):
        """The mirror holds exactly the newest listed revision per artifact
        (26.04.1 desktop-amd64, 26.04 arm64 live-server) and nothing else:
        fully compliant, so silence. The older listed 26.04 desktop-amd64
        must not surface as NEW — a listed revision whose artifact has
        moved on is cleanup material, not a fetch target (the pre-fix code
        iterated every listed ISO of a current version and fired
        NEW:ubuntu-26.04-desktop-amd64.iso here)."""
        local = ['ubuntu-26.04.1-desktop-amd64.iso',
                 'ubuntu-26.04-live-server-arm64.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local),
                            page=self.OVERLAP_PAGE)
        self.assertEqual(updates, set())

    def test_older_listed_revision_of_dead_version_grouped_stale(self):
        """The whole point release is superseded but Canonical hasn't
        pruned it yet: every artifact's newest listed revision is
        24.04.5.1, so the still-listed 24.04.5 ISOs on disk collapse to
        one grouped STALE:Ubuntu-24.04.5 — one cleanup alert for the dead
        point release instead of one per leftover file (and no per-file
        STALEs, since 24.04.5 is no longer the newest for any artifact).
        The pre-fix code went silent here entirely: every 24.04.5 file was
        listed upstream, so the stale scan skipped them all."""
        page = ('<td>ubuntu-24.04.5-desktop-amd64.iso</td>\n'
                '<td>ubuntu-24.04.5.1-desktop-amd64.iso</td>\n'
                '<td>ubuntu-24.04.5-live-server-amd64.iso</td>\n'
                '<td>ubuntu-24.04.5.1-live-server-amd64.iso</td>\n')
        local = ['ubuntu-24.04.5-desktop-amd64.iso',
                 'ubuntu-24.04.5.1-desktop-amd64.iso',
                 'ubuntu-24.04.5-live-server-amd64.iso',
                 'ubuntu-24.04.5.1-live-server-amd64.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local), page=page)
        self.assertEqual(updates, {'STALE:Ubuntu-24.04.5'})

    def test_overlap_stale_with_precise_new_for_missing_current(self):
        """Mixed: an accidental on-disk duplicate AND a genuinely missing
        current artifact at once. The duplicate alerts per-file STALE; the
        missing arm64 live-server (26.04's newest, never superseded)
        alerts in per-file form — 26.04 has a local file, so the grouped
        NEW:Ubuntu-26.04 is off the table — and must not name the older
        desktop revision."""
        local = ['ubuntu-26.04-desktop-amd64.iso',
                 'ubuntu-26.04.1-desktop-amd64.iso']
        for name in local:
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(status=' '.join(local),
                            page=self.OVERLAP_PAGE)
        self.assertEqual(updates,
                         {'STALE:ubuntu-26.04-desktop-amd64.iso',
                          'NEW:ubuntu-26.04-live-server-arm64.iso'})

    def test_malformed_page_alerts(self):
        updates = self._run(page='<html>nothing here</html>')
        self.assertIn('MALFORMED:Ubuntu-Tracker', updates)

    def test_malformed_when_no_filename_has_parseable_version(self):
        updates = self._run(page='<td>ubuntu-README.iso</td>\n')
        self.assertIn('MALFORMED:Ubuntu-Tracker', updates)

    def test_eol_clock_is_injectable_and_month_granular(self):
        """_eol_lines() honors the injected now: the same schedule page
        flips a line from active to EOL strictly after its tier-end month,
        independent of the real date. Locks in the parameter and the strict
        '<' comparison (a line is still active during its end month)."""
        page = (
            '<table>'
            '<tr><th>Version</th><th>Code name</th><th>Docs</th><th>Release</th>'
            '<th>End of Standard Support</th><th>End of Life</th></tr>'
            '<tr><td>Ubuntu 20.04 LTS</td><td>Focal Fossa</td><td>Release notes</td>'
            '<td>Apr 23, 2020</td><td>May 2025</td><td>Apr 2035</td></tr>'
            '</table>'
        )
        # Keep the other complete tables: this test varies the target
        # line's clock, not the schedule's structural validity.
        page += UBUNTU_SCHEDULE_PAGE.split('</table>', 1)[1]
        c = make_checker(nt.UbuntuChecker, self.tmp)
        c._eol_cache_path = self.eol_cache

        def _fetch(url, name):
            c._page = page + _PAD
            return True

        c.fetch = _fetch

        # 'hard' mode keys on the last tier of any kind: End of Life Apr 2035.
        self.assertNotIn('20.04', c._eol_lines(now=(2035, 4)))
        self.assertIn('20.04', c._eol_lines(now=(2035, 5)))

    def _failing_eol_fetch(self, page, now=None):
        """A checker whose schedule fetch fails (fetch() returns False
        for 'Ubuntu-EOL') while the tracker fetch is healthy — the
        transient outage the cached schedule must survive. Callers do
        c.check()."""
        c = make_checker(nt.UbuntuChecker, self.tmp)
        c._eol_cache_path = self.eol_cache

        def _fetch(url, name):
            if name == 'Ubuntu-EOL':
                return False
            c._page = page + _PAD
            return True

        c.fetch = _fetch
        if now is not None:
            # Pin the clock the same way _run() does.
            c._eol_lines = functools.partial(
                nt.UbuntuChecker._eol_lines, c, now=now)
        return c

    def test_eol_fetch_uses_fresh_cache_without_down_alert(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        c = self._failing_eol_fetch(UBUNTU_PAGE, now=UBUNTU_FROZEN_NOW)
        old_fetch = c.fetch

        def failing_fetch(url, name):
            if name == 'Ubuntu-EOL':
                c._record_failure(name, 'ubuntu.com', 'HTTP 503 Service Unavailable')
                return False
            return old_fetch(url, name)

        c.fetch = failing_fetch
        for _ in range(5):
            c.check()
        self.assertFalse(any(a.startswith('DOWN:') for a in c.updates))
        self.assertEqual(c._failures.count('Ubuntu-EOL'), 5)

    def test_eol_fetch_reports_expired_cache_but_still_filters(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        old = time.time() - 73 * 3600
        os.utime(self.eol_cache, (old, old))
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>')
        c = self._failing_eol_fetch(page, now=UBUNTU_FROZEN_NOW)
        old_fetch = c.fetch

        def failing_fetch(url, name):
            if name == 'Ubuntu-EOL':
                c._record_failure(name, 'ubuntu.com', 'HTTP 503 Service Unavailable')
                return False
            return old_fetch(url, name)

        c.fetch = failing_fetch
        c.check()
        self.assertTrue(any('DOWN:Ubuntu-EOL (ubuntu.com): HTTP 503' in a
                            and '72h limit' in a for a in c.updates))
        self.assertNotIn('NEW:Ubuntu-12.04.5', c.updates)

    def test_eol_fetch_without_cache_alerts_immediately(self):
        c = self._failing_eol_fetch(UBUNTU_PAGE, now=UBUNTU_FROZEN_NOW)
        old_fetch = c.fetch

        def failing_fetch(url, name):
            if name == 'Ubuntu-EOL':
                c._record_failure(name, 'ubuntu.com', 'HTTP 503 Service Unavailable')
                return False
            return old_fetch(url, name)

        c.fetch = failing_fetch
        c.check()
        self.assertTrue(any(a.startswith('DOWN:Ubuntu-EOL (ubuntu.com): HTTP 503')
                            and 'no usable cached schedule' in a for a in c.updates))

    # The 2026-11-24 incident shape: ubuntu.com's content cache served a
    # copy predating a row the healthy cache already holds. Parsed as a
    # live page it trips the lost-unexpired-tier check.
    _STALE = b'X-Cache-Status: STALE from content-cache-il3/1\r\n'

    @staticmethod
    def _old_schedule():
        return re.sub(r'<tr><td>Ubuntu 26\.04 LTS.*?</tr>', '', UBUNTU_SCHEDULE_PAGE)

    _OLD_SCHEDULE_LOSS = '26.04 support is no longer listed, was 2041-04'

    def _wire_eol(self, body, cache_headers=b'', failures=None, now_ts=None):
        """Run _eol_lines() through the real fetch() and HTTP parser, so
        the X-Cache-Status handling is exercised rather than mocked."""
        c = make_checker(nt.UbuntuChecker, self.tmp, failures=failures)
        raw = body.encode()
        headers = f'Content-Length: {len(raw)}\r\n'.encode() + cache_headers
        with patch('urllib.request.urlopen',
                   return_value=http_wire_response(raw, headers)):
            eol = c._eol_lines(now=UBUNTU_FROZEN_NOW, now_ts=now_ts)
        return c, eol

    def test_stale_schedule_copy_is_an_outage_not_a_changed_page(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        cache = self.eol_cache.read_bytes()
        fresh = self.eol_cache.stat().st_mtime + 60
        # Control: without a stale marker this copy is a real regression.
        c, _ = self._wire_eol(self._old_schedule(), now_ts=fresh)
        self.assertEqual(c.updates, {self._lost(self._OLD_SCHEDULE_LOSS)})
        for headers in (
                self._STALE,
                b'X-Cache-Status: UPDATING from content-cache-il3/1\r\n',
                b'X-Cache-Status: HIT from edge\r\n' + self._STALE,
                b'X-Cache-Status: HIT from edge, STALE from content-cache-il3/1\r\n'):
            with self.subTest(headers=headers):
                c, eol = self._wire_eol(self._old_schedule(), headers, now_ts=fresh)
                # A fresh cache stands in silently and keeps its verdict.
                self.assertEqual(c.updates, set())
                self.assertIn('12.04', eol)
                self.assertEqual(c._failures.count('Ubuntu-EOL'), 1)
                self.assertEqual(self.eol_cache.read_bytes(), cache)

    def test_cache_status_from_a_fresh_answer_is_still_parsed(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        fresh = self.eol_cache.stat().st_mtime + 60
        for headers in (b'X-Cache-Status: HIT from stale-node-1\r\n',
                        b'X-Cache-Status: REVALIDATED from content-cache-il3/1\r\n'):
            with self.subTest(headers=headers):
                c, _ = self._wire_eol(self._old_schedule(), headers, now_ts=fresh)
                self.assertEqual(c.updates, {self._lost(self._OLD_SCHEDULE_LOSS)})

    def test_stale_schedule_extends_the_failure_streak(self):
        """A stale answer counts as one more failure instead of resetting
        the streak, so the alert carries the real outage length."""
        self._run(now=UBUNTU_FROZEN_NOW)
        expired = self.eol_cache.stat().st_mtime + 73 * 3600
        tracker = nt.FailureTracker(self.tmp / 'failures.json', 3)
        for _ in range(4):
            tracker.increment('Ubuntu-EOL')
        c, eol = self._wire_eol(self._old_schedule(), self._STALE,
                                failures=tracker, now_ts=expired)
        self.assertEqual(tracker.count('Ubuntu-EOL'), 5)
        self.assertEqual(c.updates, {
            'DOWN:Ubuntu-EOL (ubuntu.com): StaleResponseError: served from '
            'an expired cache entry (X-Cache-Status: STALE from '
            'content-cache-il3/1) (5 consecutive failures); cached schedule '
            'is 73.0h old (72h limit)'})
        self.assertIn('12.04', eol)

    def test_stale_schedule_cannot_seed_an_empty_cache(self):
        c, eol = self._wire_eol(UBUNTU_SCHEDULE_PAGE, self._STALE)
        self.assertIsNone(eol)
        self.assertFalse(self.eol_cache.exists())
        self.assertEqual(len(c.updates), 1)
        self.assertTrue(next(iter(c.updates)).endswith(
            '(1 consecutive failures); no usable cached schedule'))

    def test_eol_cache_age_uses_the_injected_clock(self):
        """The 72-hour rule takes now_ts like the EOL dates take now, and a
        cache dated beyond the skew allowance counts as unusable rather
        than fresh -- a clock that ran ahead must not mute outages."""
        self._run(now=UBUNTU_FROZEN_NOW)
        mtime = self.eol_cache.stat().st_mtime
        skew = nt.UbuntuChecker._EOL_CACHE_CLOCK_SKEW
        prefix = 'DOWN:Ubuntu-EOL (ubuntu.com): fetch failed; '
        cases = [
            (mtime + 71 * 3600, set()),
            (mtime + 72 * 3600,
             {prefix + 'cached schedule is 72.0h old (72h limit)'}),
            (mtime - skew, set()),
            (mtime - skew - 1,
             {prefix + 'cached schedule is dated in the future'}),
            (mtime - 3 * 86400,
             {prefix + 'cached schedule is dated in the future'}),
        ]
        for now_ts, expected in cases:
            with self.subTest(offset=now_ts - mtime):
                c = make_checker(nt.UbuntuChecker, self.tmp)
                c.fetch = lambda url, name: False
                eol = c._eol_lines(now=UBUNTU_FROZEN_NOW, now_ts=now_ts)
                self.assertEqual(c.updates, expected)
                self.assertIn('12.04', eol)

    def test_schedule_fetch_failure_falls_back_to_cache(self):
        """A transient schedule-page outage no longer re-alerts past-EOL
        lines: the last-known-good schedule, cached by the prior healthy
        run, is loaded and the EOL verdict re-derived from its dates."""
        self._run(page=UBUNTU_PAGE, schedule=SCHEDULE_WITH_2510,
                  now=UBUNTU_FROZEN_NOW)
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        c = self._failing_eol_fetch(page, now=UBUNTU_FROZEN_NOW)
        c.check()
        # 12.04.5 is dropped by the cache-derived EOL set: no false NEW.
        self.assertEqual(c.updates,
                         {'MISSING:*buntu*.iso', 'NEW:Ubuntu-26.04'})

    def test_malformed_schedule_falls_back_to_cache(self):
        """A schedule page that fetches but parses to no dates still
        alerts MALFORMED:Ubuntu-EOL (a broken page is worth surfacing)
        while the cached schedule rescues this run's verdict."""
        self._run(page=UBUNTU_PAGE, schedule=SCHEDULE_WITH_2510,
                  now=UBUNTU_FROZEN_NOW)
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page,
                            schedule='<html><body>no tables here</body></html>',
                            now=UBUNTU_FROZEN_NOW)
        self.assertIn('MALFORMED:Ubuntu-EOL', updates)
        self.assertNotIn('NEW:Ubuntu-12.04.5', updates)
        self.assertIn('NEW:Ubuntu-26.04', updates)

    def test_partial_schedule_does_not_replace_valid_cache(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        cache = self.eol_cache.read_bytes()
        tracker = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                   '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        first_table = UBUNTU_SCHEDULE_PAGE.split('</table>', 1)[0] + '</table>'
        missing_row = re.sub(r'<tr><td>Ubuntu 20.04 ESM.*?</tr>', '',
                             UBUNTU_SCHEDULE_PAGE)
        for schedule, alert in (
                (first_table, 'MALFORMED:Ubuntu-EOL'),
                (missing_row, self._lost('20.04 ESM is no longer listed, was 2030-04')),
                (UBUNTU_SCHEDULE_PAGE.replace('Apr 2019', 'unknown'), 'MALFORMED:Ubuntu-EOL'),
                (UBUNTU_SCHEDULE_PAGE.replace('</tr></table>', '</table>', 1),
                 'MALFORMED:Ubuntu-EOL')):
            with self.subTest(schedule=schedule):
                updates = self._run(page=tracker, schedule=schedule,
                                    now=UBUNTU_FROZEN_NOW)
                self.assertIn(alert, updates)
                self.assertNotIn('NEW:Ubuntu-12.04.5', updates)
                self.assertEqual(self.eol_cache.read_bytes(), cache)

    def test_implausible_end_is_malformed_and_never_cached(self):
        """A date that is too late used to be cached as an extension. The
        corrected page then looked like it had shortened support, so every
        run alerted until the wrong date had passed, and until then a
        release past its support alerted as NEW."""
        page = ('<td>ubuntu-24.10-desktop-amd64.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        healthy = {'MISSING:*buntu*.iso', 'NEW:Ubuntu-26.04'}
        for good, bad, problem in (
                # Of an interim release, a digit each.
                ('Jul 2025', 'Jul 2035', "24.10 standard support can't end in 2035-07"),
                ('Jul 2025', 'Jul 2205', "24.10 standard support can't end in 2205-07"),
                # Each tier of an LTS release.
                ('May 2031', 'May 0231', "26.04 standard support can't end in 0231-05"),
                ('Apr 2019', 'Apr 2091', "12.04 ESM can't end in 2091-04"),
                ('Apr 2041', 'Apr 2401', "26.04 support can't end in 2401-04"),
                ('Apr 2041', 'Apr 1041', "26.04 support can't end in 1041-04")):
            typo = UBUNTU_SCHEDULE_PAGE.replace(good, bad)
            self.assertNotEqual(typo, UBUNTU_SCHEDULE_PAGE)
            with self.subTest(date=bad):
                self.eol_cache.unlink(missing_ok=True)
                # Without a cache there is nothing to filter 24.10 by.
                self.assertEqual(
                    self._run(page=page, schedule=typo, now=UBUNTU_FROZEN_NOW),
                    healthy | {'NEW:Ubuntu-24.10', f'MALFORMED:Ubuntu-EOL: {problem}'})
                self.assertFalse(self.eol_cache.exists())
                self.assertEqual(self._run(page=page, now=UBUNTU_FROZEN_NOW), healthy)
                cache = self.eol_cache.read_bytes()
                self.assertEqual(
                    self._run(page=page, schedule=typo, now=UBUNTU_FROZEN_NOW),
                    healthy | {f'MALFORMED:Ubuntu-EOL: {problem}'})
                self.assertEqual(self.eol_cache.read_bytes(), cache)
                # Nothing is left of it once the page is right again.
                self.assertEqual(self._run(page=page, now=UBUNTU_FROZEN_NOW), healthy)

    def test_plausible_support_lengths(self):
        """Up to 20 years for LTS releases, up to 3 for interim ones."""
        c = make_checker(nt.UbuntuChecker, self.tmp)
        for line, years, plausible in (
                ('26.04', 15, True), ('26.04', 20, True), ('26.04', 21, False),
                ('6.06', 20, True), ('6.06', 21, False), ('26.04', 0, True), ('26.04', -1, False),
                ('26.10', 1, True), ('26.10', 3, True), ('26.10', 4, False),
                ('25.04', 3, True), ('25.04', 4, False), ('25.10', -1, False)):
            with self.subTest(line=line, years=years):
                end = {line: (2000 + int(line.split('.')[0]) + years, 7)}
                data = nt.ScheduleData(std_end={}, esm_end={}, max_end=end, lts_lines=frozenset())
                self.assertEqual(c._implausible_end(data) == '', plausible)
        c._page = (Path(__file__).parent / 'fixtures' / 'ubuntu-schedule.html').read_text(
            encoding='utf-8')
        self.assertEqual(c._implausible_end(c._parse_schedule()), '')

    def test_pruned_historical_rows_preserve_eol_and_accept_new_schedule_dates(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        schedule = re.sub(r'<tr><td>Ubuntu 12\.04(?: ESM| LTS).*?</tr>', '',
                          SCHEDULE_WITH_2510)
        tracker = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>'
                   '<td>ubuntu-25.10-desktop-amd64.iso</td>'
                   '<td>ubuntu-26.04-desktop-amd64.iso</td>')
        expected = {'MISSING:*buntu*.iso', 'NEW:Ubuntu-26.04'}
        # Repeated healthy responses must not get stuck behind a cached
        # historical row, nor resurrect an old tracker ISO as NEW.
        for _ in range(2):
            self.assertEqual(self._run(page=tracker, schedule=schedule,
                                       now=UBUNTU_FROZEN_NOW), expected)
        checker = self._failing_eol_fetch(tracker, now=UBUNTU_FROZEN_NOW)
        cached = checker._eol_cache_load()
        self.assertEqual(cached.esm_end['12.04'], (2019, 4))
        self.assertEqual(cached.max_end['25.10'], (2026, 7))
        self.assertIn('12.04', cached.lts_lines)
        checker.check()
        self.assertEqual(checker.updates, expected)

    def test_fresh_schedule_dates_override_cached_dates_after_historical_pruning(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        schedule = re.sub(r'<tr><td>Ubuntu 12\.04(?: ESM| LTS).*?</tr>', '',
                          UBUNTU_SCHEDULE_PAGE)
        schedule = (schedule.replace('Apr 2041', 'Apr 2042')
                    .replace('May 2025', 'May 2024').replace('Jul 2025', 'Jul 2027'))
        tracker = ('<td>ubuntu-24.10-desktop-amd64.iso</td>'
                   '<td>ubuntu-26.04-desktop-amd64.iso</td>')
        self.assertEqual(self._run(page=tracker, schedule=schedule,
                                   now=UBUNTU_FROZEN_NOW), {
            'MISSING:*buntu*.iso', 'NEW:Ubuntu-24.10', 'NEW:Ubuntu-26.04'})
        cached = self._failing_eol_fetch(tracker)._eol_cache_load()
        # Fresh values may correct expired tiers or extend support. Moving
        # an unexpired end earlier requires an alert and cache fallback.
        self.assertEqual(cached.std_end['20.04'], (2024, 5))
        self.assertEqual(cached.max_end['26.04'], (2042, 4))
        self.assertEqual(cached.max_end['24.10'], (2027, 7))

    def test_lost_active_legacy_rows_cannot_end_support_at_an_expired_esm_date(self):
        tables = UBUNTU_SCHEDULE_PAGE.split('</table>')
        # Leave a second legacy line so losing 16.04 still produces four
        # structurally valid, nonempty tables. Otherwise this test would
        # pass via the parser's empty-table guard instead of the cache guard.
        tables[2] += ('<tr><td>Ubuntu 20.04 ESM</td><td>coverage</td>'
                      '<td>Apr 2030</td><td>5 years</td><td>Apr 2035</td></tr>')
        original = '</table>'.join(tables)
        names = ['ubuntu-16.04.7-desktop-amd64.iso',
                 'ubuntu-26.04-desktop-amd64.iso']
        for name in names:
            (self.tmp / name).write_bytes(b'x')
        tracker = ''.join(f'<td>{name}</td>' for name in names)
        status = ' '.join(names)
        self.assertEqual(self._run(status=status, page=tracker, schedule=original,
                                   now=UBUNTU_FROZEN_NOW), set())
        cache = self.eol_cache.read_bytes()
        tables[0] = re.sub(r'<tr><td>Ubuntu 16\.04 LTS.*?</tr>', '', tables[0])
        tables[2] = re.sub(r'<tr><td>Ubuntu 16\.04 ESM.*?</tr>', '', tables[2])
        incomplete = '</table>'.join(tables)
        checker = make_checker(nt.UbuntuChecker, self.tmp)
        checker._page = incomplete
        parsed = checker._parse_schedule()
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.max_end['16.04'], (2026, 4))
        for _ in range(2):
            self.assertEqual(self._run(status=status, page=tracker, schedule=incomplete,
                                       now=UBUNTU_FROZEN_NOW),
                             {self._lost('16.04 support now ends 2026-04, was 2031-04')})
            self.assertEqual(self.eol_cache.read_bytes(), cache)

    def test_shorter_unexpired_dates_are_rejected_for_each_support_tier(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        cache = self.eol_cache.read_bytes()
        for old, new, alert in (
                ('May 2031', 'May 2030', '26.04 standard support now ends 2030-05, was 2031-05'),
                ('Apr 2030', 'Apr 2029', '20.04 ESM now ends 2029-04, was 2030-04'),
                # The last of all tiers: still active, and expired by now.
                ('Apr 2031', 'Apr 2030', '16.04 support now ends 2030-04, was 2031-04'),
                ('Apr 2031', 'Apr 2026', '16.04 support now ends 2026-04, was 2031-04')):
            with self.subTest(old=old, new=new):
                schedule = UBUNTU_SCHEDULE_PAGE.replace(old, new)
                updates = self._run(schedule=schedule, now=UBUNTU_FROZEN_NOW)
                self.assertIn(self._lost(alert), updates)
                self.assertEqual(self.eol_cache.read_bytes(), cache)

    def test_lost_support_alert_names_each_line_once_and_stays_short(self):
        """Newest releases first, because those matter most. When several
        tiers of a line are affected, the one that decides its EOL is
        shown."""
        c = make_checker(nt.UbuntuChecker, self.tmp)
        c._eol_cache_path = self.eol_cache

        def data(**lines):
            ends = {name.strip('_').replace('_', '.'): end for name, end in lines.items()}
            return nt.ScheduleData(std_end=ends, esm_end={}, max_end=dict(ends),
                                   lts_lines=frozenset())

        full = data(_9_10=(2030, 1), _24_10=(2030, 2), _25_04=(2030, 3), _25_10=(2030, 4),
                    _26_10=(2030, 5))
        now = (2030, 1)
        self.assertEqual(c._lost_support(full, full, now), '')
        self.assertEqual(c._lost_support(full, data(), (2030, 6)), '')
        for page, lost in (
                (data(_9_10=(2030, 1), _24_10=(2030, 1), _25_04=(2031, 3), _25_10=(2030, 4)),
                 '26.10 support is no longer listed, was 2030-05; '
                 '24.10 support now ends 2030-01, was 2030-02'),
                (data(),
                 '26.10 support is no longer listed, was 2030-05; '
                 '25.10 support is no longer listed, was 2030-04; '
                 '25.04 support is no longer listed, was 2030-03; and 2 more')):
            with self.subTest(lost=lost):
                self.assertEqual('MALFORMED:Ubuntu-EOL: ' + c._lost_support(full, page, now),
                                 self._lost(lost))

    def test_shortened_end_date_is_rejected_until_the_cached_end_month_passes(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        cache = self.eol_cache.read_bytes()
        schedule = UBUNTU_SCHEDULE_PAGE.replace('Apr 2031', 'Apr 2030')
        for now in ((2031, 4), (2031, 5)):
            with self.subTest(now=now):
                updates = self._run(schedule=schedule, now=now)
                if now == (2031, 4):
                    self.assertIn(self._lost('16.04 support now ends 2030-04, was 2031-04'),
                                  updates)
                    self.assertEqual(self.eol_cache.read_bytes(), cache)
                else:
                    self.assertFalse([u for u in updates if u.startswith('MALFORMED:')])
                    cached = self._failing_eol_fetch(UBUNTU_PAGE)._eol_cache_load()
                    self.assertEqual(cached.max_end['16.04'], (2030, 4))

    def test_missing_unexpired_tier_is_rejected_until_its_end_month_passes(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        cache = self.eol_cache.read_bytes()
        schedule = re.sub(r'<tr><td>Ubuntu 20\.04 ESM.*?</tr>', '',
                          SCHEDULE_WITH_2510)
        for now in ((2030, 4), (2030, 5)):
            with self.subTest(now=now):
                updates = self._run(schedule=schedule, now=now)
                if now == (2030, 4):
                    self.assertIn(self._lost('20.04 ESM is no longer listed, was 2030-04'),
                                  updates)
                    self.assertEqual(self.eol_cache.read_bytes(), cache)
                else:
                    self.assertFalse([u for u in updates if u.startswith('MALFORMED:')])
                    cached = self._failing_eol_fetch(UBUNTU_PAGE)._eol_cache_load()
                    self.assertEqual(cached.esm_end['20.04'], (2030, 4))
                    self.assertEqual(cached.max_end['25.10'], (2026, 7))

    def test_expired_tier_can_be_pruned_while_its_lts_line_remains_active(self):
        self._run(now=UBUNTU_FROZEN_NOW)
        schedule = re.sub(r'<tr><td>Ubuntu 16\.04 ESM.*?</tr>', '',
                          UBUNTU_SCHEDULE_PAGE, count=1)
        tracker = ('<td>ubuntu-16.04.7-desktop-amd64.iso</td>'
                   '<td>ubuntu-26.04-desktop-amd64.iso</td>')
        self.assertEqual(self._run(page=tracker, schedule=schedule,
                                   now=UBUNTU_FROZEN_NOW), {
            'MISSING:*buntu*.iso', 'NEW:Ubuntu-16.04.7', 'NEW:Ubuntu-26.04'})
        cached = self._failing_eol_fetch(tracker)._eol_cache_load()
        self.assertEqual(cached.esm_end['16.04'], (2026, 4))
        self.assertEqual(cached.max_end['16.04'], (2031, 4))

    def test_blank_historical_point_release_date_uses_its_lines_other_row(self):
        schedule = UBUNTU_SCHEDULE_PAGE.replace('</table>',
            '<tr><td>Ubuntu 20.04.1 LTS</td><td>Focal</td><td>Docs</td>'
            '<td>Aug 2020</td><td></td><td></td></tr></table>', 1)
        updates = self._run(schedule=schedule, now=UBUNTU_FROZEN_NOW)
        self.assertNotIn('MALFORMED:Ubuntu-EOL', updates)

    def test_corrupt_cache_fails_open_without_crash(self):
        """A cache file in any shape _eol_cache_save() didn't write is
        discarded, not partially trusted: the failing run fails open
        (every line, past-EOL included, alerts) rather than crash or
        silently misplace a line's EOL."""
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        for content in ('not json at all', '[]', 'null',
                        '{"std_end": "nope"}',
                        '{"std_end": {"12.04": [2017]}}',
                        '{"std_end": {"12.04": [2017, 13]}}',
                        '{"std_end": {"12.04": [true, 4]}}',
                        '{"std_end": {}, "esm_end": {}, "max_end": {}, '
                        '"lts_lines": []}'):
            with self.subTest(content=content):
                self.eol_cache.write_text(content)
                c = self._failing_eol_fetch(page, now=UBUNTU_FROZEN_NOW)
                c.check()
                self.assertIn('NEW:Ubuntu-12.04.5', c.updates)
                self.assertIn('NEW:Ubuntu-26.04', c.updates)

    def test_cache_write_failure_keeps_the_verdict_and_iso_checks(self):
        for error in (PermissionError('read-only state'), OSError('disk full')):
            with self.subTest(error=error):
                with patch.object(nt.UbuntuChecker, '_eol_cache_save', side_effect=error):
                    updates = self._run(now=UBUNTU_FROZEN_NOW)
                self.assertIn('MISSING:*buntu*.iso', updates)
                self.assertIn('NEW:Ubuntu-24.04', updates)
                self.assertTrue(any(u.startswith('ERROR:Ubuntu-EOL-cache:')
                                    for u in updates))

    def test_non_utf8_cache_fails_open(self):
        self.eol_cache.write_bytes(b'\xff')
        c = self._failing_eol_fetch('<td>ubuntu-26.04-desktop-amd64.iso</td>')
        c.check()
        self.assertIn('NEW:Ubuntu-26.04', c.updates)

    def test_cache_stores_dates_not_verdict(self):
        """The cache holds dates, not a verdict: 25.10 is still active
        when the cache is written at (2026, 6) (its tier ends Jul 2026),
        but a later run whose schedule fetch fails at UBUNTU_FROZEN_NOW
        (2026, 8) must drop it from the re-derived verdict."""
        page = ('<td>ubuntu-25.10-desktop-amd64.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        updates = self._run(page=page, schedule=SCHEDULE_WITH_2510,
                            now=(2026, 6))
        self.assertIn('NEW:Ubuntu-25.10', updates)
        c = self._failing_eol_fetch(page, now=UBUNTU_FROZEN_NOW)
        c.check()
        self.assertEqual(c.updates,
                         {'MISSING:*buntu*.iso', 'NEW:Ubuntu-26.04'})
        self.assertNotIn('NEW:Ubuntu-25.10', c.updates)

    def test_healthy_run_repairs_corrupt_cache(self):
        """A corrupt cache is ignored for one run (fail open); the next
        healthy run overwrites it with a fresh parse, so the following
        failing run falls back to the repaired schedule."""
        page = ('<td>ubuntu-12.04.5-desktop-i386.iso</td>\n'
                '<td>ubuntu-26.04-desktop-amd64.iso</td>\n')
        self.eol_cache.write_text('garbage')
        c = self._failing_eol_fetch(page, now=UBUNTU_FROZEN_NOW)
        c.check()
        self.assertIn('NEW:Ubuntu-12.04.5', c.updates)
        self._run(page=page, schedule=SCHEDULE_WITH_2510,
                  now=UBUNTU_FROZEN_NOW)
        c2 = make_checker(nt.UbuntuChecker, self.tmp)
        c2._eol_cache_path = self.eol_cache
        self.assertIsNotNone(c2._eol_cache_load())
        c3 = self._failing_eol_fetch(page, now=UBUNTU_FROZEN_NOW)
        c3.check()
        self.assertEqual(c3.updates,
                         {'MISSING:*buntu*.iso', 'NEW:Ubuntu-26.04'})


# ProxmoxChecker

# The checker scrapes the exact ISO filenames from the download hrefs on the
# Proxmox downloads page, so the fixture mirrors that real structure
# (enterprise.proxmox.com/iso/*.iso links) rather than prose.
PROXMOX_PAGE = (
    '<a href="https://enterprise.proxmox.com/iso/proxmox-ve_8.2-1.iso">proxmox-ve_8.2-1.iso</a>\n'
    '<a href="https://enterprise.proxmox.com/iso/proxmox-ve_8.2-2.iso">proxmox-ve_8.2-2.iso</a>\n'
)


class TestProxmoxChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, status='', page=PROXMOX_PAGE):
        c = make_checker(nt.ProxmoxChecker, self.tmp, known_torrents=status)
        c.fetch = fake_fetch_fn(c, page)
        c.check()
        return c.updates

    def test_new_version_alerts(self):
        updates = self._run()
        self.assertIn('NEW:proxmox-ve_8.2-1', updates)
        self.assertIn('NEW:proxmox-ve_8.2-2', updates)

    def test_no_alert_when_in_status(self):
        updates = self._run(status='proxmox-ve_8.2-2.iso')
        self.assertNotIn('NEW:proxmox-ve_8.2-2', updates)

    def test_stale_same_major_alerts(self):
        old = self.tmp / 'proxmox-ve_8.1-1.iso'
        old.write_bytes(b'x' * 100)
        # 8.1-1 is on disk but not on the page (page has 8.2-x); same major → STALE
        updates = self._run(status='proxmox-ve_8.2-2.iso')
        self.assertIn('STALE:proxmox-ve_8.1-1.iso', updates)

    def test_dropped_old_major_alerts(self):
        old = self.tmp / 'proxmox-ve_7.4-1.iso'
        old.write_bytes(b'x' * 100)
        updates = self._run(status='proxmox-ve_8.2-2.iso')
        self.assertIn('DROPPED:Proxmox-7', updates)

    def test_zero_byte_not_alerted(self):
        old = self.tmp / 'proxmox-ve_8.1-1.iso'
        old.write_bytes(b'')
        updates = self._run(status='proxmox-ve_8.2-2.iso')
        self.assertNotIn('STALE:proxmox-ve_8.1-1.iso', updates)

    def test_broken_symlink_not_alerted(self):
        """A dangling symlink is skipped like a zero-byte file: glob()
        returns it, but stat() would follow the missing target and raise
        FileNotFoundError, killing the checker mid-scan."""
        old = self.tmp / 'proxmox-ve_8.1-1.iso'
        old.symlink_to('no-such-target.iso')
        updates = self._run(status='proxmox-ve_8.2-2.iso')
        self.assertNotIn('STALE:proxmox-ve_8.1-1.iso', updates)

    def test_malformed_page_alerts(self):
        updates = self._run(page='<html>no versions</html>')
        self.assertIn('MALFORMED:Proxmox-Downloads', updates)

    def test_non_numeric_page_version_does_not_crash(self):
        """The extraction regex also matches a letter after 'proxmox-ve_',
        so a malformed upstream filename must be skipped when building
        page_majors instead of crashing the checker on None.group(1); its
        own NEW: alert must still fire, and so must the numeric version's."""
        page = (
            '<a href="https://enterprise.proxmox.com/iso/proxmox-ve_9.1-1.iso">proxmox-ve_9.1-1.iso</a>\n'
            '<a href="https://enterprise.proxmox.com/iso/proxmox-ve_beta.iso">proxmox-ve_beta.iso</a>\n'
        )
        updates = self._run(page=page)
        self.assertIn('NEW:proxmox-ve_9.1-1', updates)
        self.assertIn('NEW:proxmox-ve_beta', updates)


# FedoraChecker

FEDORA_JSON = json.dumps([
    {
        'name': '41',
        'torrents': [
            {'torrent': 'Fedora-Workstation-Live-x86_64-41.torrent'},
            {'torrent': 'Fedora-Server-dvd-x86_64-41.torrent'},
        ],
    },
    {
        'name': '42',
        'torrents': [
            {'torrent': 'Fedora-Workstation-Live-x86_64-42.torrent'},
            {'torrent': 'Fedora-Server-dvd-x86_64-42.torrent'},
        ],
    },
])

# A stable (42) alongside a landing pre-release (45_Beta). Pre-releases
# must be ignored: no NEW for the beta, no per-torrent alerts, and no
# DROPPED when the final later replaces it.
FEDORA_JSON_WITH_BETA = json.dumps([
    {
        'name': '42',
        'torrents': [
            {'torrent': 'Fedora-Workstation-Live-x86_64-42.torrent'},
        ],
    },
    {
        'name': '45_Beta',
        'torrents': [
            {'torrent': 'Fedora-Workstation-Live-x86_64-45_Beta.torrent'},
        ],
    },
])


class TestFedoraChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, status='', page=FEDORA_JSON):
        c = make_checker(nt.FedoraChecker, self.tmp, known_torrents=status)
        c.fetch = fake_fetch_fn(c, page)
        c.check()
        return c.updates

    def test_new_version_alerts_when_no_local_dirs(self):
        updates = self._run()
        self.assertIn('NEW:Fedora-41', updates)
        self.assertIn('NEW:Fedora-42', updates)

    def test_beta_landing_does_not_alert_new(self):
        """A pre-release (45_Beta) appearing on the tracker is not a
        mirrored release, so it must not fire NEW:Fedora-45_Beta (or any
        per-torrent beta alert) even with no local directory for it yet."""
        updates = self._run(page=FEDORA_JSON_WITH_BETA)
        self.assertIn('NEW:Fedora-42', updates)
        self.assertFalse(
            any('45_Beta' in u for u in updates),
            f'Unexpected beta alert: {updates}',
        )

    def test_local_beta_dir_is_ignored(self):
        """A directory on disk for a beta is not a mirrored release either,
        so it must not alert DROPPED (the tracker's 45_Beta is not a stable
        version) and must not produce per-torrent NEW/ORPHAN/STALE."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64-45_Beta').mkdir()
        updates = self._run(page=FEDORA_JSON_WITH_BETA)
        self.assertIn('NEW:Fedora-42', updates)
        self.assertFalse(
            any('45_Beta' in u for u in updates),
            f'Unexpected beta alert: {updates}',
        )

    def test_all_prerelease_tracker_yields_no_alerts(self):
        """A tracker listing only pre-releases (no stable yet) is a
        transient state, not a shape change: no NEW and no MALFORMED."""
        beta_only = json.dumps([
            {
                'name': '45_Beta',
                'torrents': [
                    {'torrent': 'Fedora-Workstation-Live-x86_64-45_Beta.torrent'},
                ],
            },
        ])
        updates = self._run(page=beta_only)
        self.assertEqual(updates, set())

    def test_no_new_alert_when_local_dirs_exist(self):
        (self.tmp / 'Fedora-Workstation-Live-x86_64-42').mkdir()
        updates = self._run(status='Fedora-Workstation-Live-x86_64-42')
        self.assertNotIn('NEW:Fedora-42', updates)

    def test_missing_torrent_within_known_version_alerts_new(self):
        """When one torrent dir exists for a version but another is absent
        from both disk and transmission, the missing one alerts NEW."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64-42').mkdir()
        updates = self._run(status='Fedora-Workstation-Live-x86_64-42')
        self.assertIn('NEW:Fedora-Server-dvd-x86_64-42', updates)

    def test_orphan_torrent_within_known_version_alerts(self):
        """A torrent directory on disk but absent from transmission status
        should produce an ORPHAN alert."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64-42').mkdir()
        (self.tmp / 'Fedora-Server-dvd-x86_64-42').mkdir()
        updates = self._run(status='Fedora-Workstation-Live-x86_64-42')
        self.assertIn('ORPHAN:Fedora-Server-dvd-x86_64-42', updates)

    def test_dropped_version_alerts(self):
        # Version 40 exists locally but is absent from the tracker JSON
        (self.tmp / 'Fedora-Workstation-Live-x86_64-40').mkdir()
        updates = self._run()
        self.assertIn('DROPPED:Fedora-40', updates)

    def test_stray_directory_without_version_suffix_not_treated_as_dropped(self):
        """Fedora-*-*/ matches a directory even if its last hyphen-segment
        isn't actually a version number (e.g. a partial rename leaving
        behind 'Fedora-Workstation-Live-x86_64', with no trailing -42).
        rsplit('-', 1)[-1] would extract 'x86_64' and, since that never
        matches any real tracker version, produce a spurious
        DROPPED:Fedora-x86_64. Fedora versions are always bare integers
        (confirmed against the live tracker), so anything non-digit
        should be silently ignored instead."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64').mkdir()
        updates = self._run()
        self.assertFalse(
            any(u.startswith('DROPPED:Fedora-x86_64') for u in updates),
            f'Unexpected spurious DROPPED alert: {updates}',
        )

    def test_stale_directory_alerted(self):
        # Version 41 Workstation exists locally but was removed from the tracker
        (self.tmp / 'Fedora-Workstation-Live-x86_64-41').mkdir()
        json_without_workstation = json.dumps([
            {
                'name': '41',
                'torrents': [{'torrent': 'Fedora-Server-dvd-x86_64-41.torrent'}],
            },
        ])
        updates = self._run(
            status='Fedora-Server-dvd-x86_64-41',
            page=json_without_workstation,
        )
        self.assertIn('STALE:Fedora-Workstation-Live-x86_64-41', updates)

    def test_malformed_json_alerts(self):
        updates = self._run(page='not json at all')
        self.assertIn('MALFORMED:Fedora-Tracker', updates)

    def test_empty_version_list_alerts(self):
        updates = self._run(page='[]')
        self.assertIn('MALFORMED:Fedora-Tracker', updates)

    def test_dict_top_level_alerts_malformed(self):
        # A wrapped payload (top-level object instead of the bare list)
        # is a structure change, not a usable tracker page
        updates = self._run(page='{"name": "42"}')
        self.assertIn('MALFORMED:Fedora-Tracker', updates)

    def test_all_malformed_entries_alert_malformed(self):
        page = json.dumps([
            42,
            {'name': 41},
            {'name': '40', 'torrents': 'not a list'},
        ])
        updates = self._run(page=page)
        self.assertIn('MALFORMED:Fedora-Tracker', updates)

    def test_malformed_entries_do_not_break_valid_versions(self):
        """A malformed stable version alerts without blocking the usable
        version's checks or turning the bad version into a removal."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64-42').mkdir()
        page = json.dumps([
            'garbage',
            {'name': 41, 'torrents': []},
            {'name': '41', 'torrents': 'not a list'},
            {
                'name': '42',
                'torrents': [
                    {'torrent': 'Fedora-Workstation-Live-x86_64-42.torrent'},
                ],
            },
        ])
        updates = self._run(
            status='Fedora-Workstation-Live-x86_64-42',
            page=page,
        )
        self.assertIn('MALFORMED:Fedora-Tracker', updates)
        self.assertNotIn('NEW:Fedora-42', updates)
        self.assertFalse(any(u.startswith('EXCEPTION') for u in updates))

    def test_null_torrents_key_entry_is_skipped(self):
        """A null torrent list reports malformed metadata, not a dropped
        version: the tracker explicitly says the version still exists."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64-41').mkdir()
        (self.tmp / 'Fedora-Workstation-Live-x86_64-42').mkdir()
        page = json.dumps([
            {'name': '41', 'torrents': None},
            {
                'name': '42',
                'torrents': [
                    {'torrent': 'Fedora-Workstation-Live-x86_64-42.torrent'},
                ],
            },
        ])
        updates = self._run(
            status=(
                'Fedora-Workstation-Live-x86_64-41 '
                'Fedora-Workstation-Live-x86_64-42'
            ),
            page=page,
        )
        self.assertNotIn('DROPPED:Fedora-41', updates)
        self.assertIn('MALFORMED:Fedora-Tracker', updates)
        self.assertNotIn('NEW:Fedora-42', updates)
        self.assertFalse(any(u.startswith('EXCEPTION') for u in updates))

    def test_non_dict_torrent_items_are_skipped(self):
        """Malformed items inside a valid entry's torrent list are
        skipped individually; the one usable torrent keeps the version
        tracked and its directory recognized as current."""
        (self.tmp / 'Fedora-Workstation-Live-x86_64-42').mkdir()
        page = json.dumps([
            {
                'name': '42',
                'torrents': [
                    'not a dict',
                    {'no_torrent_key': True},
                    {'torrent': 7},
                    {'torrent': 'Fedora-Workstation-Live-x86_64-42.torrent'},
                ],
            },
        ])
        updates = self._run(
            status='Fedora-Workstation-Live-x86_64-42',
            page=page,
        )
        self.assertIn('MALFORMED:Fedora-Tracker', updates)
        self.assertNotIn('NEW:Fedora-42', updates)
        self.assertNotIn('STALE:Fedora-Workstation-Live-x86_64-42', updates)


    def test_unusable_version_metadata_never_implies_removal(self):
        name = 'Fedora-Workstation-Live-x86_64-42'
        (self.tmp / name).mkdir()
        for fields in ({}, {'torrents': []}, {'torrents': None},
                       {'torrents': 'bad'}, {'torrents': [None]},
                       {'torrents': [{'torrent': ''}]}):
            with self.subTest(fields=fields):
                page = json.dumps([
                    dict(name='42', **fields),
                    {'name': '43', 'torrents': [
                        {'torrent': 'Fedora-Server-dvd-x86_64-43.torrent'}]},
                ])
                self.assertEqual(self._run(status=name, page=page), {
                    'MALFORMED:Fedora-Tracker', 'NEW:Fedora-43'})

    def test_unidentified_entries_never_imply_dropped_versions(self):
        local = 'Fedora-Workstation-Live-x86_64-42'
        (self.tmp / local).mkdir()
        bad_entries = [None, 42, {}, {'torrents': []}]
        bad_entries.extend({'name': name, 'torrents': [
            {'torrent': local + '.torrent'}]}
            for name in (42, True, None, '', [], {}))
        for entry in bad_entries:
            with self.subTest(entry=entry):
                page = json.dumps([entry, {'name': '43', 'torrents': [
                    {'torrent': 'Fedora-Server-dvd-x86_64-43.torrent'}]}])
                self.assertEqual(self._run(status=local, page=page), {
                    'MALFORMED:Fedora-Tracker', 'NEW:Fedora-43'})

    def test_renamed_version_is_malformed_not_dropped(self):
        """Only a bare number is a release here, so one under another name
        used to be passed over like a pre-release, and its directories
        alerted as DROPPED."""
        local = 'Fedora-Workstation-Live-x86_64-44'
        (self.tmp / local).mkdir()
        for name in ('Fedora 44', 'fedora-44', 'f44', '44.0', '44-Beta', '44_', 'Rawhide'):
            with self.subTest(name=name):
                page = json.dumps([
                    {'name': name, 'torrents': [{'torrent': f'{local}.torrent'}]},
                    {'name': '45', 'torrents': [
                        {'torrent': 'Fedora-Workstation-Live-x86_64-45.torrent'}]}])
                # The others are still checked.
                self.assertEqual(self._run(status=local, page=page),
                                 {'MALFORMED:Fedora-Tracker', 'NEW:Fedora-45'})

    def test_every_form_of_prerelease_name_is_passed_over(self):
        local = 'Fedora-Workstation-Live-x86_64-44'
        (self.tmp / local).mkdir()
        page = json.dumps([
            {'name': name, 'torrents': [{'torrent': f'{local}{name[2:]}.torrent'}]}
            for name in ('44', '45_Alpha', '45_Beta', '45_RC1', '45_RC-1.2', '45_Beta TC3')])
        self.assertEqual(self._run(status=local, page=page), set())

    def test_unidentified_entry_cannot_make_a_known_version_stale(self):
        local = 'Fedora-Workstation-Live-x86_64-42'
        (self.tmp / local).mkdir()
        page = json.dumps([
            {'name': 42, 'torrents': [{'torrent': local + '.torrent'}]},
            {'name': '42', 'torrents': [
                {'torrent': 'Fedora-Server-dvd-x86_64-42.torrent'}]},
        ])
        self.assertEqual(self._run(status=local, page=page), {
            'MALFORMED:Fedora-Tracker', 'NEW:Fedora-Server-dvd-x86_64-42'})

    def test_partial_torrent_list_checks_valid_files_without_false_stale(self):
        local = 'Fedora-Workstation-Live-x86_64-42'
        (self.tmp / local).mkdir()
        page = json.dumps([{'name': '42', 'torrents': [
            {'torrent': 'Fedora-Server-dvd-x86_64-42.torrent'}, None]}])
        self.assertEqual(self._run(status=local, page=page), {
            'MALFORMED:Fedora-Tracker', 'NEW:Fedora-Server-dvd-x86_64-42'})


# AlmaChecker

ALMA_PAGE = (
    '<a href="/isos/x86_64/9.4.html">AlmaLinux 9.4 x86_64</a>'
    '<a href="/isos/aarch64/9.4.html">AlmaLinux 9.4 aarch64</a>'
    '<a href="/isos/x86_64/10.0.html">AlmaLinux 10.0 x86_64</a>'
)


class TestAlmaChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, status='', page=ALMA_PAGE):
        c = make_checker(nt.AlmaChecker, self.tmp, known_torrents=status)
        c.fetch = fake_fetch_fn(c, page)
        c.check()
        return c.updates

    def test_new_major_alerts_when_no_local_dirs(self):
        updates = self._run()
        self.assertIn('NEW:AlmaLinux-9', updates)
        self.assertIn('NEW:AlmaLinux-10', updates)

    def test_new_point_release_when_only_older_version_present(self):
        # Major 9 dir exists but at 9.3, not 9.4
        (self.tmp / 'AlmaLinux-9.3-x86_64').mkdir()
        updates = self._run()
        self.assertIn('NEW:AlmaLinux-9.4', updates)

    def test_no_alert_when_current_version_in_status(self):
        (self.tmp / 'AlmaLinux-9.4-x86_64').mkdir()
        (self.tmp / 'AlmaLinux-9.4-aarch64').mkdir()
        status = 'AlmaLinux-9.4-x86_64 AlmaLinux-9.4-aarch64'
        updates = self._run(status=status)
        self.assertNotIn('NEW:AlmaLinux-9', updates)
        self.assertNotIn('NEW:AlmaLinux-9.4', updates)

    def test_stale_point_release_grouped_not_per_arch(self):
        """Two arch directories left over from a superseded point release
        collapse into one STALE:AlmaLinux-VER instead of one per arch."""
        for arch in ('x86_64', 'aarch64'):
            (self.tmp / f'AlmaLinux-9.3-{arch}').mkdir()
            (self.tmp / f'AlmaLinux-9.4-{arch}').mkdir()
        status = 'AlmaLinux-9.4-x86_64 AlmaLinux-9.4-aarch64'
        updates = self._run(status=status)
        self.assertEqual(
            [u for u in updates if u.startswith('STALE:')],
            ['STALE:AlmaLinux-9.3'],
        )

    def test_dropped_major_alerts(self):
        # Major 8 dirs exist locally but absent from the page
        (self.tmp / 'AlmaLinux-8.10-x86_64').mkdir()
        updates = self._run()
        self.assertIn('DROPPED:AlmaLinux-8', updates)

    def test_missing_arch_alerts_new_dir(self):
        """When current version exists for one arch but not another, the
        missing arch should produce a NEW:AlmaLinux-VER-ARCH alert."""
        (self.tmp / 'AlmaLinux-9.4-x86_64').mkdir()
        updates = self._run(status='AlmaLinux-9.4-x86_64')
        self.assertIn('NEW:AlmaLinux-9.4-aarch64', updates)
        self.assertNotIn('NEW:AlmaLinux-9.4-x86_64', updates)

    def test_orphan_arch_dir_alerts(self):
        """A current-version arch directory on disk but absent from
        transmission status should produce an ORPHAN alert."""
        (self.tmp / 'AlmaLinux-9.4-x86_64').mkdir()
        (self.tmp / 'AlmaLinux-9.4-aarch64').mkdir()
        updates = self._run(status='AlmaLinux-9.4-x86_64')
        self.assertIn('ORPHAN:AlmaLinux-9.4-aarch64', updates)

    def test_malformed_page_alerts(self):
        updates = self._run(page='<html>no isos links</html>')
        self.assertIn('MALFORMED:AlmaLinux-isos.html', updates)


    def test_removed_architecture_in_current_version_alerts_stale(self):
        names = ['AlmaLinux-9.4-x86_64', 'AlmaLinux-9.4-aarch64']
        for name in names:
            (self.tmp / name).mkdir()
        page = '<a href="/isos/x86_64/9.4.html">AlmaLinux 9.4</a>'
        self.assertEqual(self._run(status=' '.join(names), page=page),
                         {'STALE:AlmaLinux-9.4-aarch64'})


# DebianChecker (mocks subprocess.run)

# Every torrent filename on cdimage.debian.org is the ISO name with .torrent
# appended, e.g. debian-12.9.0-amd64-DVD-1.iso.torrent. The .iso matters: it's
# what ends up in local filenames and in transmission's status output, so the
# fixture needs it too or the version-vs-file matching below tests the wrong
# thing. (The previous fixture omitted it — harmless for the old per-file
# checks, but it would have hidden a false-positive STALE in the new
# version-grouping logic, since a local "foo.iso" can never string-match an
# upstream "foo" with no extension.)
DEBIAN_RSYNC_OUTPUT = (
    'drwxr-xr-x          4,096 2025/01/01 00:00:00 .\n'
    'drwxr-xr-x          4,096 2025/01/01 00:00:00 12.9.0-amd64-DVD-1\n'
    '-rw-r--r-- 982024192 2025/01/01 00:00:00 '
    '12.9.0-amd64-DVD-1/debian-12.9.0-amd64-DVD-1.iso.torrent\n'
    'drwxr-xr-x          4,096 2025/01/01 00:00:00 12.9.0-arm64-DVD-1\n'
    '-rw-r--r-- 982024192 2025/01/01 00:00:00 '
    '12.9.0-arm64-DVD-1/debian-12.9.0-arm64-DVD-1.iso.torrent\n'
)

# A wider release spanning the -edu/-live/-mac variants and a numbered source
# disc, to check the version regex against every filename shape it has to
# parse — these are exactly the families that produced the 46-alert spam.
DEBIAN_RSYNC_OUTPUT_WIDE = DEBIAN_RSYNC_OUTPUT + (
    '-rw-r--r--      12,345 2025/01/01 00:00:00 debian-edu-12.9.0-amd64-netinst.iso.torrent\n'
    '-rw-r--r--      12,345 2025/01/01 00:00:00 debian-live-12.9.0-amd64-kde.iso.torrent\n'
    '-rw-r--r--      12,345 2025/01/01 00:00:00 debian-mac-12.9.0-amd64-netinst.iso.torrent\n'
    '-rw-r--r--      12,345 2025/01/01 00:00:00 '
    '12.9.0-source-DVD-1/debian-12.9.0-source-DVD-1.iso.torrent\n'
)


# rsync's stderr for a plain failure: the specific diagnosis first, then the
# generic "rsync error: ... (code N)" summary line. DebianChecker reports the
# first non-blank line plus the exit code; the summary line only restates it.
DEBIAN_RSYNC_STDERR_FIRST = (
    'rsync: [receiver] write failed on "x": No space left on device (28)'
)
DEBIAN_RSYNC_STDERR = (
    DEBIAN_RSYNC_STDERR_FIRST + '\n'
    'rsync error: error in file IO (code 11) at receiver.c(378) '
    '[receiver=3.2.7]\n'
)


class TestDebianChecker(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _rsync(self, stdout=DEBIAN_RSYNC_OUTPUT, returncode=0, stderr=''):
        r = MagicMock()
        r.returncode = returncode
        r.stdout = stdout
        # subprocess.run(text=True) always yields a str here. Leaving the
        # MagicMock auto-attribute in place would let .splitlines() "work"
        # (iterating a MagicMock yields nothing) and silently skip the very
        # stderr handling the failure tests are meant to exercise.
        r.stderr = stderr
        return r

    def _checker_after_failures(self, prior, display=None):
        """A DebianChecker whose persisted counter already holds `prior`
        consecutive failures, so its next failure is number prior + 1.
        Returns (checker, tracker)."""
        ftrack_path = self.tmp / 'f.json'
        ftrack_path.write_text(json.dumps({'Debian': prior}))
        ftrack = nt.FailureTracker(ftrack_path, 3)
        c = make_checker(nt.DebianChecker, self.tmp, failures=ftrack,
                         display=display)
        return c, ftrack

    def _run(self, status='', rsync_result=None):
        if rsync_result is None:
            rsync_result = self._rsync()
        c = make_checker(nt.DebianChecker, self.tmp, known_torrents=status)
        with patch('subprocess.run', return_value=rsync_result):
            c.check()
        return c.updates

    def test_version_bump_grouped_not_per_file(self):
        """The original bug report, in miniature: a version bump used to
        alert once per file on both sides (46 NEW + 46 STALE for a real
        Debian point release). Old-version files on disk plus a new version
        upstream must collapse to one NEW:Debian-VER and one STALE:Debian-VER
        with no individual per-file alerts leaking through."""
        for name in ('debian-12.8.0-amd64-DVD-1.iso', 'debian-12.8.0-arm64-DVD-1.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run()
        self.assertEqual(updates, {'NEW:Debian-12.9.0', 'STALE:Debian-12.8.0'})

    def test_no_local_isos_alerts_missing(self):
        """Completely empty disk pairs MISSING with a single grouped
        NEW:Debian-VER rather than one NEW: per upstream file."""
        status = 'debian-12.9.0-amd64-DVD-1.iso debian-12.9.0-arm64-DVD-1.iso'
        updates = self._run(status=status)
        self.assertEqual(updates, {'MISSING:debian-*.iso', 'NEW:Debian-12.9.0'})

    def test_no_alert_when_current_version_fully_present(self):
        for name in ('debian-12.9.0-amd64-DVD-1.iso', 'debian-12.9.0-arm64-DVD-1.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        status = 'debian-12.9.0-amd64-DVD-1.iso debian-12.9.0-arm64-DVD-1.iso'
        updates = self._run(status=status)
        self.assertEqual(updates, set())

    def test_missing_file_within_current_version_alerts_individually(self):
        """Once mirroring for the current release has started, a file
        that's still missing alerts by name instead of waiting on the
        group alert — mirrors FedoraChecker's per-torrent fallback."""
        (self.tmp / 'debian-12.9.0-amd64-DVD-1.iso').write_bytes(b'x' * 100)
        status = 'debian-12.9.0-amd64-DVD-1.iso'
        updates = self._run(status=status)
        self.assertEqual(updates, {'NEW:debian-12.9.0-arm64-DVD-1.iso'})

    def test_orphan_within_current_version_alerts(self):
        """A current-version file on disk but unknown to transmission is
        still an individual ORPHAN once mirroring has started."""
        for name in ('debian-12.9.0-amd64-DVD-1.iso', 'debian-12.9.0-arm64-DVD-1.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        status = 'debian-12.9.0-amd64-DVD-1.iso'  # arm64 exists but isn't tracked
        updates = self._run(status=status)
        self.assertEqual(updates, {'ORPHAN:debian-12.9.0-arm64-DVD-1.iso'})

    def test_stale_same_version_file_alerts_individually(self):
        """A file matching the CURRENT version but dropped from the tracker
        isn't something a version-level alert can express, so it should
        still surface by name rather than being swallowed by the group."""
        for name in ('debian-12.9.0-amd64-DVD-1.iso', 'debian-12.9.0-arm64-DVD-1.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        (self.tmp / 'debian-12.9.0-oldvariant-1.iso').write_bytes(b'x' * 100)
        status = 'debian-12.9.0-amd64-DVD-1.iso debian-12.9.0-arm64-DVD-1.iso'
        updates = self._run(status=status)
        self.assertEqual(updates, {'STALE:debian-12.9.0-oldvariant-1.iso'})

    def test_duplicate_rsync_names_are_checked_once(self):
        iso = 'debian-12.9.0-amd64-DVD-1.iso'
        (self.tmp / iso).write_bytes(b'x')
        c = make_checker(nt.DebianChecker, self.tmp, iso)
        result = self._rsync(stdout=DEBIAN_RSYNC_OUTPUT * 2)
        with patch('subprocess.run', return_value=result), \
             patch.object(c, 'check_iso', wraps=c.check_iso) as check:
            c.check()
        self.assertEqual(c.updates, {'NEW:debian-12.9.0-arm64-DVD-1.iso'})
        self.assertEqual(len(check.call_args_list), 2)

    def test_version_parsed_across_edu_live_mac_and_source_variants(self):
        """The point release must parse correctly regardless of where the
        -edu/-live/-mac tag or the source-disc numbering shifts it in the
        filename — the grouping in every other test here depends on it."""
        for name in ('debian-12.8.0-amd64-DVD-1.iso', 'debian-12.8.0-arm64-DVD-1.iso'):
            (self.tmp / name).write_bytes(b'x' * 100)
        updates = self._run(rsync_result=self._rsync(stdout=DEBIAN_RSYNC_OUTPUT_WIDE))
        self.assertEqual(updates, {'NEW:Debian-12.9.0', 'STALE:Debian-12.8.0'})

    def test_rsync_failure_increments_counter(self):
        ftrack_path = self.tmp / 'f.json'
        ftrack_path.write_text('{}')
        ftrack = nt.FailureTracker(ftrack_path, 3)
        c = make_checker(nt.DebianChecker, self.tmp, failures=ftrack)
        with patch('subprocess.run', return_value=self._rsync(returncode=11)):
            c.check()
        self.assertEqual(ftrack._counts.get('Debian', 0), 1)

    def test_rsync_failure_updates_display(self):
        """A plain nonzero-exit rsync failure should update the live status
        board too, matching the timeout branch -- previously only the
        timeout path did this, leaving --verbose mode silent about an
        ordinary rsync failure. The board now shows the same reason the
        alert carries (exit code plus rsync's own first stderr line)."""
        display = MagicMock()
        c, _ = self._checker_after_failures(0, display=display)
        with patch('subprocess.run', return_value=self._rsync(
                returncode=11, stderr=DEBIAN_RSYNC_STDERR)):
            c.check()
        display.update.assert_any_call(
            'DebianChecker',
            f'failed: rsync exit 11: {DEBIAN_RSYNC_STDERR_FIRST}')

    def test_rsync_failure_at_threshold_alerts(self):
        """The third consecutive failure raises DOWN:<domain> carrying the
        exit code, rsync's own diagnosis (first stderr line) and the
        consecutive-failure count -- not just the bare domain."""
        c, _ = self._checker_after_failures(2)
        with patch('subprocess.run', return_value=self._rsync(
                returncode=11, stderr=DEBIAN_RSYNC_STDERR)):
            c.check()
        self.assertEqual(
            c.updates,
            {'DOWN:cdimage.debian.org: rsync exit 11: '
             f'{DEBIAN_RSYNC_STDERR_FIRST} (3 consecutive failures)'},
        )

    def test_rsync_failure_below_threshold_no_alert(self):
        """Transient outages stay silent until the threshold: the second
        consecutive failure counts but must not alert, for either failure
        mode."""
        failures = {
            'nonzero exit': dict(return_value=self._rsync(
                returncode=11, stderr=DEBIAN_RSYNC_STDERR)),
            'timeout': dict(side_effect=subprocess.TimeoutExpired(
                'rsync', nt.DebianChecker._RSYNC_TIMEOUT)),
        }
        for label, kwargs in failures.items():
            with self.subTest(label):
                c, ftrack = self._checker_after_failures(1)
                with patch('subprocess.run', **kwargs):
                    c.check()
                self.assertEqual(c.updates, set())
                self.assertEqual(ftrack.count('Debian'), 2)

    def test_rsync_failure_reports_first_nonblank_stderr_line(self):
        """rsync's specific diagnosis is the first non-blank stderr line;
        leading blank lines are skipped and the trailing generic
        'rsync error: ... (code N)' summary is left out, since the exit
        code is reported separately."""
        stderr = (
            '\n   \n'
            'rsync: failed to connect to cdimage.debian.org '
            '(2001:6b0:19::165): Connection refused (111)\n'
            'rsync error: error in socket IO (code 10) at '
            'clientserver.c(139) [Receiver=3.2.7]\n'
        )
        c, _ = self._checker_after_failures(2)
        with patch('subprocess.run', return_value=self._rsync(
                returncode=10, stderr=stderr)):
            c.check()
        self.assertEqual(
            c.updates,
            {'DOWN:cdimage.debian.org: rsync exit 10: rsync: failed to '
             'connect to cdimage.debian.org (2001:6b0:19::165): Connection '
             'refused (111) (3 consecutive failures)'},
        )

    def test_rsync_failure_without_stderr_still_reports_exit_code(self):
        c, _ = self._checker_after_failures(2)
        with patch('subprocess.run', return_value=self._rsync(
                returncode=12, stderr='')):
            c.check()
        self.assertEqual(
            c.updates,
            {'DOWN:cdimage.debian.org: rsync exit 12: no stderr output '
             '(3 consecutive failures)'},
        )

    def test_rsync_failure_stderr_detail_truncated(self):
        """An enormous first stderr line is capped at 200 characters so one
        pathological message can't flood the healthchecks.io body."""
        c, _ = self._checker_after_failures(2)
        with patch('subprocess.run', return_value=self._rsync(
                returncode=11, stderr='x' * 500 + '\n')):
            c.check()
        self.assertEqual(
            c.updates,
            {'DOWN:cdimage.debian.org: rsync exit 11: ' + 'x' * 200 +
             ' (3 consecutive failures)'},
        )

    def test_rsync_failure_count_reflects_prior_failures(self):
        c, _ = self._checker_after_failures(5)
        with patch('subprocess.run', return_value=self._rsync(
                returncode=11, stderr=DEBIAN_RSYNC_STDERR)):
            c.check()
        (alert,) = c.updates
        self.assertTrue(alert.endswith('(6 consecutive failures)'), alert)

    def test_rsync_timeout_increments_counter(self):
        ftrack_path = self.tmp / 'f.json'
        ftrack_path.write_text('{}')
        ftrack = nt.FailureTracker(ftrack_path, 3)
        c = make_checker(nt.DebianChecker, self.tmp, failures=ftrack)
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('rsync', 60)):
            c.check()
        self.assertEqual(ftrack._counts.get('Debian', 0), 1)

    def test_rsync_timeout_at_threshold_alerts(self):
        """A timeout names itself and the limit that was hit, so a hung
        rsync is distinguishable at a glance from a refused connection."""
        limit = nt.DebianChecker._RSYNC_TIMEOUT
        c, _ = self._checker_after_failures(2)
        with patch('subprocess.run',
                   side_effect=subprocess.TimeoutExpired('rsync', limit)):
            c.check()
        self.assertEqual(
            c.updates,
            {f'DOWN:cdimage.debian.org: rsync timed out after {limit}s '
             '(3 consecutive failures)'},
        )

    def test_rsync_timeout_updates_display(self):
        limit = nt.DebianChecker._RSYNC_TIMEOUT
        display = MagicMock()
        c, _ = self._checker_after_failures(0, display=display)
        with patch('subprocess.run',
                   side_effect=subprocess.TimeoutExpired('rsync', limit)):
            c.check()
        display.update.assert_any_call(
            'DebianChecker', f'failed: rsync timed out after {limit}s')

    def test_rsync_runs_with_the_class_timeout(self):
        """The limit passed to subprocess.run and the one quoted in the
        alert come from the same constant, so they can't drift apart."""
        c = make_checker(nt.DebianChecker, self.tmp)
        with patch('subprocess.run', return_value=self._rsync()) as run:
            c.check()
        self.assertEqual(run.call_args.kwargs['timeout'],
                         nt.DebianChecker._RSYNC_TIMEOUT)

    def test_malformed_rsync_output_alerts(self):
        # rsync succeeds but returns no .torrent lines
        updates = self._run(rsync_result=self._rsync(stdout='drwxr-xr-x 4,096 2025/01/01 .\n'))
        self.assertIn('MALFORMED:Debian-Tracker', updates)

    def test_malformed_when_no_filename_has_parseable_version(self):
        """rsync succeeds and returns a .torrent file, but nothing in the
        name is a parseable version — MALFORMED rather than crashing on
        an empty ver_key() sort."""
        stdout = '-rw-r--r-- 123 2025/01/01 00:00:00 debian-README.torrent\n'
        updates = self._run(rsync_result=self._rsync(stdout=stdout))
        self.assertIn('MALFORMED:Debian-Tracker', updates)


class FakeTransmission:
    """Stands in for transmission-remote, the daemon behind it and the
    clock. Behaves like 4.1.5: a request to announce returns at once, the
    answer arrives later, and until then --info-trackers shows the one
    before it. A torrent that is paused or was announced less than two
    minutes ago isn't announced, without any sign of that. The daemon's own
    clock is up to a second behind."""

    NOW = 1_797_949_830

    def __init__(self, test):
        self.test = test
        self.now = self.NOW
        # Seconds the tracker takes to answer.
        self.delay = 1
        self.modern = True
        self.torrents = {}
        # Every command, without the program's path.
        self.calls = []
        test.enterContext(patch('time.time', side_effect=lambda: self.now + 0.5))
        test.enterContext(patch('time.sleep', side_effect=self._sleep))
        self.run = test.enterContext(
            patch('subprocess.run', side_effect=self.transmission_remote))

    def _sleep(self, seconds):
        self.now += seconds

    def hold(self, torrent_id, old, new, age=3600, paused=False):
        """Hold a torrent whose latest announce, age seconds ago, got old,
        and whose next one gets new. Both are (result, succeeded, timed
        out) with the last two optional. An age of None means that none has
        finished since Transmission started."""
        latest = (0, '') if age is None else (self.now - age, *old)
        self.torrents[torrent_id] = {
            'latest': latest, 'new': new, 'paused': paused, 'due': None}

    def transmission_remote(self, command, **options):
        self.test.assertEqual(command[0], nt.TRANSMISSION_REMOTE)
        # A tracker's reason can be cut in the middle of a character.
        errors = 'replace' if '--info-trackers' in command else 'strict'
        self.test.assertEqual(options, {
            'capture_output': True, 'text': True, 'encoding': 'utf-8',
            'errors': errors, 'timeout': nt.TRANSMISSION_TIMEOUT})
        self.calls.append(command[1:])
        if '--reannounce' in command:
            self.test.assertEqual([command[1], *command[3:]], ['--torrent', '--reannounce'])
            for torrent_id in command[2].split(','):
                torrent = self.torrents[int(torrent_id)]
                if not torrent['paused'] and self.now - 1 - torrent['latest'][0] >= 120:
                    torrent['due'] = self.now + self.delay
            return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
        self.test.assertEqual([*command[1:3], *command[4:]],
                              ['--json', '--torrent', '--info-trackers'])
        torrent = self.torrents[int(command[3])]
        if torrent['due'] is not None and self.now >= torrent['due']:
            torrent['latest'], torrent['due'] = (torrent['due'], *torrent['new']), None
        # The program's output is bytes: 127 of the result, decoded as asked.
        when, result, *flags = torrent['latest']
        result = result.encode()[:127].decode('utf-8', errors)
        reply = tracker_reply(when, result, *flags, modern=self.modern)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(reply), stderr='')


class TestTrackerChecker(unittest.TestCase):
    """Refusal streaks: which torrents are announced again, what counts as
    a refusal, and when it alerts."""

    NAME = 'Fedora-Security-Live-x86_64-45'
    # opentracker's answer for an info hash missing from its whitelist, which
    # Fedora's tracker gave for its 45 x86_64 Labs torrents in 2026-12.
    REFUSAL = 'Requested download is not authorized for use with this tracker.'
    TRANSIENT = (
        'Tracker HTTP response 500 (Internal Server Error)',
        'Tracker HTTP response 502 (Bad Gateway)',
        'Tracker HTTP response 503 (Service Unavailable)',
        'Tracker HTTP response 504 (Gateway Timeout)',
        'Tracker HTTP response 429 (Too Many Requests)',
        'Tracker HTTP response 408 (Request Timeout)',
        # The tracker closed the connection without answering.
        'Tracker HTTP response 0 (No Response)',
    )
    # (result, succeeded, timed out) of an announce that got no answer.
    # Unlike a transient answer, it leaves the refusal before it showing.
    NO_ANSWER = (
        ('Could not connect to tracker', False, False),
        ('Could not connect to tracker', False, True),
        ('Tracker did not respond', False, True),
    )
    ACCEPTED = ('Success', True, False)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / 'failures.json'
        self._exclude()
        self.daemon = FakeTransmission(self)

    def _exclude(self, *names):
        """Replace the exclusions for the rest of the test. The shipped
        entries come and go with upstream tickets, so no test uses them."""
        self.enterContext(patch.object(nt, 'TRACKER_EXCLUSIONS', frozenset(names)))

    def _run(self, *torrents, age=3600, latest=ACCEPTED, paused=()):
        """One hourly run: load the counters, check this snapshot's
        (name, code, message) rows, save. The tracker answers a new
        announce with the same message, unless a fourth item gives its
        (result, succeeded, timed out). IDs count up from 101. None stands
        for an unreadable error state. The torrents were announced age
        seconds ago, or not yet since Transmission started if that is None,
        and those named in paused are paused. A torrent that shows an error
        got that message; one that shows none (code 0) got latest."""
        self.daemon.now += 3600
        self.daemon.calls.clear()
        failures = nt.FailureTracker(self.state, nt.FAIL_THRESHOLD)
        rows = None
        if torrents != (None,):
            rows = []
            for torrent_id, (name, code, message, *answer) in enumerate(torrents, 101):
                rows.append(nt.TorrentState(name, code, message, torrent_id))
                self.daemon.hold(torrent_id, (message,) if code else latest,
                                 *(answer or [(message,)]), age=age, paused=name in paused)
            rows = tuple(sorted(rows))
        c = make_checker(nt.TrackerChecker, self.tmp, failures=failures,
                         torrent_states=rows)
        c.check()
        failures.save()
        return c.updates

    def _count(self, name=NAME):
        return nt.FailureTracker(self.state, nt.FAIL_THRESHOLD).count(f'Tracker:{name}')

    def _alert(self, runs, name=NAME, reason=REFUSAL, answered=True):
        since = '' if answered else ', then no answer'
        return f'TRACKER:{name}: {reason} ({runs} consecutive runs{since})'

    def _runs_without_an_answer(self):
        """Each kind of run that has no news about the torrent, as a
        function that does one."""
        for answer in self.NO_ANSWER:
            yield lambda answer=answer: self._run((self.NAME, 2, self.REFUSAL, answer))
            # Transmission has started the torrent since it was refused.
            yield lambda answer=answer: self._run((self.NAME, 0, '', answer), age=None)
        yield lambda: self._run((self.NAME, 2, self.REFUSAL), paused=(self.NAME,))
        yield lambda: self._run((self.NAME, 2, self.TRANSIENT[2]))
        yield lambda: self._run((self.NAME, 3, 'No data found!'))

    def test_refusal_alerts_from_the_third_consecutive_run(self):
        refused = (self.NAME, 2, self.REFUSAL)
        self.assertEqual(self._run(refused), set())
        self.assertEqual(self._run(refused), set())
        self.assertEqual(self._run(refused), {self._alert(3)})
        # Repeats every run until the condition clears, with the count.
        self.assertEqual(self._run(refused), {self._alert(4)})

    def test_transient_answers_neither_count_nor_reset_a_streak(self):
        for message in self.TRANSIENT:
            with self.subTest(message=message):
                self.state.unlink(missing_ok=True)
                # Alone, a transient answer never alerts or even counts.
                for _ in range(5):
                    self.assertEqual(self._run((self.NAME, 2, message)), set())
                self.assertFalse(self.state.exists())
                self._run((self.NAME, 2, self.REFUSAL))
                self._run((self.NAME, 2, self.REFUSAL))
                for _ in range(2):  # a third would end the streak
                    self.assertEqual(self._run((self.NAME, 2, message)), set())
                self.assertEqual(self._count(), 2)
                self.assertEqual(self._run((self.NAME, 2, self.REFUSAL)),
                                 {self._alert(3)})

    def test_a_local_error_holds_the_streak(self):
        """A local error stops the torrent, so Transmission stops
        announcing it: no news about the tracker either way."""
        self._run((self.NAME, 2, self.REFUSAL))
        self._run((self.NAME, 2, self.REFUSAL))
        self.assertEqual(self._run((self.NAME, 3, 'No data found!')), set())
        self.assertEqual(self._count(), 2)
        self.assertEqual(self._run((self.NAME, 2, self.REFUSAL)), {self._alert(3)})

    def test_clean_announce_or_warning_ends_the_streak(self):
        """No error after a successful announce, or a warning (which comes
        with one), means the tracker accepted the torrent."""
        for clean in ((), ((self.NAME, 0, ''),),
                      ((self.NAME, 1, 'announce interval too short'),)):
            with self.subTest(clean=clean):
                self.state.unlink(missing_ok=True)
                self._run((self.NAME, 2, self.REFUSAL))
                self._run((self.NAME, 2, self.REFUSAL))
                self.assertEqual(self._run(*clean), set())
                self.assertEqual(self._count(), 0)
                self._run((self.NAME, 2, self.REFUSAL))
                self.assertEqual(self._run((self.NAME, 2, self.REFUSAL)), set())

    def test_a_started_torrent_is_asked_about_again_before_its_streak_ends(self):
        """Transmission drops a torrent's error whenever it starts it, so
        after a restart, or a pause, a refused one looks clean. That is no
        reason to end its streak, or to skip the alert it has been raising.
        The list no longer has the reason, so without an answer the alert
        goes on without one."""
        refused = (self.REFUSAL,)
        outcomes = [(refused, {self._alert(15)}, 15), (self.ACCEPTED, set(), 0)]
        outcomes += [(answer, {self._alert(14, reason='refused', answered=False)}, 14)
                     for answer in self.NO_ANSWER]
        for modern in (True, False):
            # Not announced since the restart, or announced before the pause.
            for age, latest in ((None, None), (3600, refused), (3600, self.NO_ANSWER[2])):
                for answer, alerts, count in outcomes:
                    with self.subTest(modern=modern, latest=latest, answer=answer):
                        self.daemon.modern = modern
                        self.state.write_text(json.dumps({f'Tracker:{self.NAME}': 14}))
                        self.assertEqual(self._run(
                            (self.NAME, 0, '', answer), age=age, latest=latest), alerts)
                        self.assertEqual(self._count(), count)

    def test_torrent_without_an_error_is_only_asked_about_if_it_is_unclear(self):
        """Nearly every torrent shows no error. Only one with a streak is
        looked up, and only one whose latest announce didn't succeed is
        announced again, together with those that show a refusal."""
        self.state.write_text(json.dumps({'Tracker:accepted.iso': 5, 'Tracker:started.iso': 5}))
        accepted, other = ('accepted.iso', 0, ''), ('other.iso', 0, '')
        # The tracker would refuse this one now, but there's no need to ask.
        self.assertEqual(self._run((*accepted, (self.REFUSAL,)), other), set())
        self.assertEqual(self.daemon.calls, [
            ['--json', '--torrent', '101', '--info-trackers']])
        self.assertEqual(json.loads(self.state.read_text()), {})

        self.state.write_text(json.dumps({'Tracker:started.iso': 5}))
        self.assertEqual(
            self._run(other, (self.NAME, 2, self.REFUSAL), ('started.iso', 0, '', (self.REFUSAL,)),
                      age=None),
            {self._alert(6, name='started.iso')})
        self.assertEqual(self.daemon.calls[:2], [
            ['--json', '--torrent', '103', '--info-trackers'],
            ['--torrent', '102,103', '--reannounce']])
        self.assertEqual(self._count(), 1)

    def test_streak_ends_once_transmission_no_longer_reports_refusals(self):
        """It doesn't for a torrent with several trackers, and there are
        none if the last one was removed. Asking about such a torrent on
        every run could go on for ever."""
        reply = tracker_reply(self.daemon.now, self.REFUSAL)
        refused = reply['result']['torrents'][0]['tracker_stats']
        for trackers in ([], refused * 2):
            with self.subTest(trackers=len(trackers)):
                self.state.write_text(json.dumps({f'Tracker:{self.NAME}': 5}))
                self.daemon.run.side_effect = lambda command, **options: (
                    self.daemon.calls.append(command[1:]) or subprocess.CompletedProcess(
                        command, 0, stderr='', stdout=json.dumps({'jsonrpc': '2.0', 'result': {
                            'torrents': [{'tracker_stats': trackers}]}})))
                self.assertEqual(self._run((self.NAME, 0, '')), set())
                self.assertEqual(self._count(), 0)
                self.assertFalse(any('--reannounce' in call for call in self.daemon.calls))

    def test_removed_torrent_streak_is_dropped_and_distro_counters_are_kept(self):
        self.state.write_text(json.dumps({
            'Fedora': 2, 'Linux-Mint-21.3': 1, 'Tracker:gone.iso': 2,
            'Silent-tracker:gone.iso': 1, f'Tracker:{self.NAME}': 1,
            # From a check for silent trackers, removed on 2026-12-23.
            'Silent-tracker:bttracker.debian.org:6969': 24,
        }))
        self.assertEqual(self._run((self.NAME, 2, self.REFUSAL)), set())
        self.assertEqual(json.loads(self.state.read_text()), {
            'Fedora': 2, 'Linux-Mint-21.3': 1, f'Tracker:{self.NAME}': 2,
        })

    def test_client_errors_and_tracker_reasons_count_as_refusals(self):
        """Only overload and outage statuses are transient. A tracker that
        moved (404) or refuses us (403), and any reason it words itself,
        including the UDP failure texts, keep counting."""
        for message in ('Tracker HTTP response 404 (Not Found)',
                        'Tracker HTTP response 403 (Forbidden)',
                        'Tracker HTTP response 410 (Gone)',
                        'Unregistered torrent',
                        'Service temporarily unavailable (503)',
                        'Unknown error', 'IPv4 connection failed'):
            with self.subTest(message=message):
                self.state.unlink(missing_ok=True)
                self._run((self.NAME, 2, message))
                self._run((self.NAME, 2, message))
                self.assertEqual(self._run((self.NAME, 2, message)),
                                 {self._alert(3, reason=message)})

    def test_alert_is_one_bounded_line(self):
        """The reason is the tracker's own text and the name comes from a
        .torrent: neither may split the alert or reach the terminal raw."""
        name = 'odd\nname\x1b.iso'
        message = 'denied\r\nNEW:injected\t\x1b[31m' + 'x' * 1000
        for _ in range(3):
            updates = self._run((name, 2, message))
        (alert,) = updates
        self.assertEqual(len(alert.splitlines()), 1)
        self.assertNotIn('\x1b', alert)
        self.assertTrue(alert.startswith(
            'TRACKER:odd\\nname\\x1b.iso: denied NEW:injected \\x1b[31mxxx'), alert)
        self.assertTrue(alert.endswith(' (3 consecutive runs)'), alert)
        # Transmission keeps 127 bytes of the reason; don't rely on that.
        long_result = tracker_reply(self.daemon.now + 3600, message)
        self.daemon.run.side_effect = lambda command, **options: subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(long_result), stderr='')
        (alert,) = self._run((name, 2, message))
        reason = alert.removeprefix('TRACKER:odd\\nname\\x1b.iso: ')
        self.assertEqual(len(reason.removesuffix(' (4 consecutive runs)')), 200)

    def test_empty_reason_is_still_reported(self):
        for _ in range(3):
            updates = self._run((self.NAME, 2, ''))
        self.assertEqual(updates, {self._alert(3, reason='no reason given')})

    def test_unreadable_error_state_alerts_malformed_and_keeps_streaks(self):
        self._run((self.NAME, 2, self.REFUSAL))
        self._run((self.NAME, 2, self.REFUSAL))
        self._run((self.NAME, 2, self.TRANSIENT[2]))
        before = json.loads(self.state.read_text())
        self.assertEqual(before, {f'Tracker:{self.NAME}': 2, f'Silent-tracker:{self.NAME}': 1})
        for _ in range(5):
            self.assertEqual(self._run(None), {'MALFORMED:Transmission-errors'})
        self.assertEqual(json.loads(self.state.read_text()), before)
        self.assertEqual(self._run((self.NAME, 2, self.REFUSAL)), {self._alert(3)})

    def test_same_name_counts_once_per_run(self):
        """Two torrents can share a name; the streak is per name and per
        run, and a refusal outweighs a sibling's inconclusive state."""
        rows = ((self.NAME, 2, self.REFUSAL), (self.NAME, 2, self.TRANSIENT[2]),
                (self.NAME, 3, 'No data found!'))
        self._run(*rows)
        self._run(*rows)
        self.assertEqual(self._count(), 2)
        self.assertEqual(self._run(*rows), {self._alert(3)})
        # Also when the sibling's own refusal turns out to be over, or it
        # gets no answer.
        for answer in (self.ACCEPTED, self.NO_ANSWER[0]):
            sibling = (self.NAME, 2, self.REFUSAL, answer)
            self._run(sibling, rows[0])
            self._run(rows[0], sibling)
        self.assertEqual(json.loads(self.state.read_text()), {f'Tracker:{self.NAME}': 7})

    def test_excluded_torrent_is_skipped_and_similar_names_still_alert(self):
        """An exclusion silences one exact name, even one whose streak is
        long past the threshold when it is added."""
        shorter, longer = self.NAME[:-1], f'{self.NAME}0'
        self.state.write_text(json.dumps({f'Tracker:{self.NAME}': 96,
                                          f'Silent-tracker:{self.NAME}': 1}))
        self._exclude(self.NAME)
        rows = [(name, 2, self.REFUSAL) for name in (shorter, self.NAME, longer)]
        self.assertEqual(self._run(*rows), set())
        self.assertEqual(json.loads(self.state.read_text()),
                         {f'Tracker:{shorter}': 1, f'Tracker:{longer}': 1})
        self.assertEqual(self._run(*rows), set())
        self.assertEqual(self._run(*rows), {self._alert(3, name=shorter),
                                            self._alert(3, name=longer)})

    def test_deleting_an_exclusion_starts_the_count_over(self):
        """If upstream's fix didn't work, the alert comes back by itself."""
        refused = (self.NAME, 2, self.REFUSAL)
        self._exclude(self.NAME)
        for _ in range(5):
            self.assertEqual(self._run(refused), set())
        self._exclude()
        self.assertEqual(self._run(refused), set())
        self.assertEqual(self._run(refused), set())
        self.assertEqual(self._run(refused), {self._alert(3)})

    def test_refusal_showing_is_not_counted_if_the_tracker_has_the_torrent_again(self):
        """2026-12-21: Debian's tracker refused a torrent for a while, and
        Transmission went on showing that until it was told to announce
        again. The run does that itself, so it neither alerts nor needs
        anyone to step in, however long the streak was."""
        name, refusal = 'debian-live-13.8.0-amd64-lxqt.iso', 'torrent not found'
        for modern in (True, False):
            for runs in (0, 1, 2, 3, 14):
                with self.subTest(modern=modern, runs=runs):
                    self.daemon.modern = modern
                    self.state.write_text(json.dumps({f'Tracker:{name}': runs}))
                    self.assertEqual(self._run((name, 2, refusal, self.ACCEPTED)), set())
                    self.assertEqual(self._count(name), 0)

    def test_missed_answers_end_a_streak_only_after_three_in_a_row(self):
        """R is a run on which the tracker refuses, - one without an answer,
        and ! one that alerts. A tracker that misses some answers must not
        look like it had taken the torrent back, over and over. One that is
        down is not reported, so its refusals from before that aren't
        either, until it has refused again for as long as at first."""
        for runs, alerts in (('RRR-R--RR', '  !!!!!!!'),
                             ('RRR-----', '  !!!   '),
                             ('RRR---RRR-', '  !!!   !!'),
                             ('RRR--R--R--R', '  !!!!!!!!!!'),
                             ('R-R--R', '     !'),
                             ('RR---RR', '       '),
                             ('---RRR', '     !')):
            for kind, unanswered in enumerate(self._runs_without_an_answer()):
                with self.subTest(runs=runs, kind=kind):
                    self.state.unlink(missing_ok=True)
                    got = ''
                    for run in runs:
                        updates = (self._run((self.NAME, 2, self.REFUSAL)) if run == 'R'
                                   else unanswered())
                        got += '!' if updates else ' '
                    self.assertEqual(got, alerts)

    def test_kinds_of_missed_answers_add_up(self):
        """It takes three in a row, not three of a kind."""
        for _ in range(3):
            self._run((self.NAME, 2, self.REFUSAL))
        timeout, transient, local = (list(self._runs_without_an_answer())[i] for i in (4, 7, 8))
        self.assertEqual(timeout(), {self._alert(3, answered=False)})
        # What the list shows by now isn't the refusal.
        self.assertEqual(transient(), {self._alert(3, reason='refused', answered=False)})
        self.assertEqual(json.loads(self.state.read_text()), {
            f'Tracker:{self.NAME}': 3, f'Silent-tracker:{self.NAME}': 2})
        self.assertEqual(local(), set())
        self.assertEqual(json.loads(self.state.read_text()), {})

    def test_an_announce_without_an_answer_holds_the_streak(self):
        """No news about the torrent either way."""
        for modern in (True, False):
            for answer in (*self.NO_ANSWER, *((message,) for message in self.TRANSIENT)):
                with self.subTest(modern=modern, answer=answer):
                    self.daemon.modern = modern
                    self.state.unlink(missing_ok=True)
                    self._run((self.NAME, 2, self.REFUSAL))
                    self._run((self.NAME, 2, self.REFUSAL))
                    for _ in range(2):  # a third would end the streak
                        self.assertEqual(
                            self._run((self.NAME, 2, self.REFUSAL, answer)), set())
                    self.assertEqual(self._count(), 2)
                    self.assertEqual(self._run((self.NAME, 2, self.REFUSAL)),
                                     {self._alert(3)})

    def test_one_refusal_followed_by_silence_never_alerts(self):
        """Transmission shows a refusal until an announce succeeds. If the
        tracker then stops answering, that can be all night."""
        self._run((self.NAME, 2, self.REFUSAL))
        for _ in range(13):
            self.assertEqual(
                self._run((self.NAME, 2, self.REFUSAL, self.NO_ANSWER[2])), set())
        self.assertEqual(self._count(), 0)

    def test_unrecognized_answer_counts_as_a_refusal(self):
        """Only what is known not to be a refusal is left out. New or
        translated wording must not be able to silence the check."""
        for result in ('Tracker hat nicht geantwortet', 'could not connect to tracker'):
            with self.subTest(result=result):
                self.state.unlink(missing_ok=True)
                for _ in range(3):
                    updates = self._run((self.NAME, 2, self.REFUSAL, (result,)))
                self.assertEqual(updates, {self._alert(3, reason=result)})

    def test_reason_cut_inside_a_character_still_counts(self):
        """Transmission keeps 127 bytes of the reason. In 4.1.5 that can
        end in half a character, which isn't valid UTF-8."""
        for _ in range(3):
            updates = self._run((self.NAME, 2, 'é' * 150))
        self.assertEqual(updates, {self._alert(3, reason='é' * 63 + '\ufffd')})

    def test_torrents_showing_a_refusal_are_announced_again_before_judging(self):
        """All in one call, on every run: before, at and after the alert
        threshold. Judging first would count an answer from the run before,
        and could alert up to an hour after the tracker recovered. Excluded
        torrents, overloaded trackers and errors that aren't about the
        tracker are left alone."""
        self._exclude('excluded.iso')
        rows = (('excluded.iso', 2, self.REFUSAL),
                ('refused.iso', 2, self.REFUSAL),
                ('overloaded.iso', 2, self.TRANSIENT[2]),
                ('silent.iso', 2, self.REFUSAL, self.NO_ANSWER[0]),
                ('closed.iso', 2, self.TRANSIENT[-1]),
                ('missing.iso', 3, 'No data found!'),
                ('warned.iso', 1, 'announce interval too short'))
        for runs in range(1, 5):
            alerts = {self._alert(runs, name='refused.iso')} if runs >= 3 else set()
            self.assertEqual(self._run(*rows), alerts)
            self.assertEqual(self.daemon.calls, [
                ['--torrent', '102,104', '--reannounce'],
                # The first look still shows the old answer.
                ['--json', '--torrent', '102', '--info-trackers'],
                ['--json', '--torrent', '102', '--info-trackers'],
                ['--json', '--torrent', '104', '--info-trackers'],
            ])

    def test_nothing_is_announced_again_when_nothing_is_refused(self):
        self._exclude('excluded.iso')
        for rows in ((), (('excluded.iso', 2, self.REFUSAL),
                          ('overloaded.iso', 2, self.TRANSIENT[2]),
                          ('missing.iso', 3, 'No data found!'),
                          ('warned.iso', 1, 'announce interval too short'))):
            with self.subTest(rows=rows):
                self._run(*rows)
                self.assertEqual(self.daemon.calls, [])
        # Something is wrong with the daemon's answers: don't ask for more.
        self._run(None)
        self.assertEqual(self.daemon.calls, [])

    def test_slow_answers_are_waited_for_together(self):
        """Transmission gives an announce 45 seconds, and may let a scrape
        of up to 30 finish first. The torrents are announced at the same
        time, so more of them don't take longer."""
        rows = [(f'{i}.iso', 2, self.REFUSAL) for i in range(8)]
        for delay in (0, 1, 45, 75):
            with self.subTest(delay=delay):
                self.state.unlink(missing_ok=True)
                self.daemon.delay = delay
                started = self.daemon.now + 3600
                self._run(*rows)
                self.assertEqual(self.daemon.now - started, delay)
                self.assertEqual({self._count(name) for name, *_ in rows}, {1})

    def test_waiting_for_an_answer_ends(self):
        """A paused torrent isn't announced, and gives no sign of that.
        What it still shows is no evidence. However many there are, they
        must not keep the run from ending or the next torrent from being
        judged."""
        paused = [f'{i}.iso' for i in range(5)]
        names = [*paused, self.NAME]
        self.state.write_text(json.dumps({f'Tracker:{name}': 2 for name in names}))
        started = self.daemon.now + 3600
        self.assertEqual(
            self._run(*((name, 2, self.REFUSAL) for name in names), paused=paused),
            {self._alert(3)})
        self.assertEqual(self.daemon.now - started, 90)
        self.assertEqual({self._count(name) for name in paused}, {2})

    def test_answer_from_the_past_two_minutes_stands(self):
        """Transmission doesn't announce again that soon, such as when the
        script is run twice in a row. Older than that, only the new answer
        will do."""
        for age, waited, count in ((0, 0, 1), (120, 0, 1), (130, 1, 0), (3600, 1, 0)):
            with self.subTest(age=age):
                self.state.unlink(missing_ok=True)
                started = self.daemon.now + 3600
                self._run((self.NAME, 2, self.REFUSAL, self.ACCEPTED), age=age)
                self.assertEqual((self.daemon.now - started, self._count()), (waited, count))

    def test_newest_answer_counts_if_there_are_several_trackers(self):
        """Transmission only records the error for a torrent with one
        tracker, but the list can be edited while the error is showing.
        One it never announced to has no time or result."""
        now = self.daemon.now + 3600
        never = (0, '')
        for count, *announces in ((1, (now, self.REFUSAL), never),
                                  (1, never, (now, self.REFUSAL)),
                                  (1, (now - 60, *self.ACCEPTED), (now, self.REFUSAL)),
                                  (0, (now, *self.ACCEPTED), (now - 60, self.REFUSAL))):
            with self.subTest(announces=announces):
                self.state.unlink(missing_ok=True)
                self.daemon.now = now - 3600
                first, second = (tracker_reply(*announce) for announce in announces)
                first['result']['torrents'][0]['tracker_stats'] += (
                    second['result']['torrents'][0]['tracker_stats'])
                self.daemon.run.side_effect = lambda command, **options: (
                    subprocess.CompletedProcess(command, 0, stdout=json.dumps(first), stderr=''))
                self._run((self.NAME, 2, self.REFUSAL))
                self.assertEqual(self._count(), count)

    def test_failed_transmission_call_alerts_once_and_leaves_every_streak_alone(self):
        """Not knowing what the tracker answered is neither a refusal nor a
        clean announce. The first failure ends the check, so a daemon that
        hangs costs one timeout, not one per refused torrent."""
        def reply(*trackers, rows=1):
            return json.dumps({'jsonrpc': '2.0', 'id': 12, 'result': {
                'torrents': [{'tracker_stats': list(trackers)}] * rows}})

        good = tracker_reply(self.daemon.now + 3600, self.REFUSAL)
        good = good['result']['torrents'][0]['tracker_stats'][0]
        # Either call can fail like this.
        failures = {
            'no program': FileNotFoundError('transmission-remote missing'),
            'hung daemon': subprocess.TimeoutExpired('transmission-remote',
                                                     nt.TRANSMISSION_TIMEOUT),
            'exit 1': (1, reply(good), 'Connection refused\nsecond line'),
        }
        lookups = {
            **failures,
            'no output': (0, '', ''),
            'RPC error': (0, json.dumps({'jsonrpc': '2.0', 'error': {'message': 'no'}}), ''),
        }
        # A successful reply that doesn't say what the tracker answered.
        unusable = {
            'unknown ID': reply(rows=0),
            'two torrents': reply(good, rows=2),
            'row not an object': json.dumps({'jsonrpc': '2.0', 'result': {'torrents': [None]}}),
            'no tracker list': json.dumps({'jsonrpc': '2.0', 'result': {'torrents': [{}]}}),
            'no trackers': reply(),
            'tracker not an object': reply(good, None),
        }
        for field, *invalid in (('last_announce_time', None, '1797949830', 1797949830.0, True),
                                ('last_announce_result', None, 5),
                                ('last_announce_succeeded', None, 0),
                                ('last_announce_timed_out', None, 'no')):
            unusable[f'no {field}'] = reply(
                {key: value for key, value in good.items() if key != field})
            for value in invalid:
                unusable[f'{field}={value!r}'] = reply({**good, field: value})
        lookups |= {label: (0, stdout, '') for label, stdout in unusable.items()}
        refused = ((self.NAME, 2, self.REFUSAL), ('other.iso', 2, self.REFUSAL))
        # These are looked up before anything is announced.
        started = ((self.NAME, 0, ''), ('other.iso', 0, ''))
        outcomes = {('announce', label): (refused, [failure])
                    for label, failure in failures.items()}
        outcomes |= {('lookup', label): (refused, [(0, '', ''), failure])
                     for label, failure in lookups.items()}
        outcomes |= {('first lookup', label): (started, [failure])
                     for label, failure in lookups.items() if label != 'no trackers'}
        before = {f'Tracker:{self.NAME}': 2, 'Tracker:other.iso': 7, 'Tracker:gone.iso': 4,
                  'Silent-tracker:other.iso': 2}
        for (call, label), (torrents, steps) in outcomes.items():
            with self.subTest(label, call=call):
                self.state.write_text(json.dumps(before))
                self.daemon.run.reset_mock()
                self.daemon.run.side_effect = [
                    step if isinstance(step, Exception) else
                    subprocess.CompletedProcess([], *step) for step in steps]
                (alert,) = self._run(*torrents)
                self.assertTrue(alert.startswith('ERROR:transmission: '), alert)
                self.assertEqual(len(alert.splitlines()), 1)
                if label in unusable:
                    self.assertIn('no usable tracker details for torrent 101', alert)
                self.assertEqual(self.daemon.run.call_count, len(steps))
                self.assertEqual(json.loads(self.state.read_text()), before)


# main() guard tests

class TestMain(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.iso_dir = self.tmp / 'Downloads'
        self.query = self.enterContext(patch('subprocess.run', return_value=
            subprocess.CompletedProcess([], 0, stdout=json.dumps({
                'jsonrpc': '2.0', 'id': 7, 'result': {'torrents': []},
            }), stderr='')))

    def _run_main(self, rsync_present=True, argv=None, extra_patches=None):
        patches = {
            'ISO_DIR': self.iso_dir,
            'FAIL_FILE': self.tmp / 'failures.json',
            'LOCK_FILE': self.tmp / 'lock',
            # The shipped entries come and go; no test may depend on them.
            'TRACKER_EXCLUSIONS': frozenset(),
        }
        if extra_patches:
            patches.update(extra_patches)
        ctx_managers = [patch.object(nt, k, v) for k, v in patches.items()]
        # _run() bails out early when rsync is absent, so pin shutil.which to a
        # deterministic value: the suite must behave identically whether or not
        # the CI image happens to ship rsync (the almalinux:10 container does
        # not). Default to present so these tests reach the checks under test;
        # test_missing_rsync_returns_1 opts out with rsync_present=False.
        ctx_managers.append(patch.object(
            nt.shutil, 'which',
            return_value=('/usr/bin/rsync' if rsync_present else None)))
        for ctx in ctx_managers:
            ctx.start()
        try:
            # Explicit argv (default []) so the test runner's own
            # command line never leaks into argument parsing.
            ret = nt.main(argv=argv if argv is not None else [])
        finally:
            for ctx in ctx_managers:
                ctx.stop()
        return ret

    def _start_process(self, root, check, limit=None, **options):
        """Start main() for ArchChecker as a real process, with this source
        for its check(self) and all of its files in root. It doesn't outlive
        the test, which matters if the time limit is what is broken."""
        (root / 'Downloads').mkdir(parents=True)
        program = textwrap.dedent("""
            import importlib.util, re, sys, time
            from pathlib import Path
            spec = importlib.util.spec_from_file_location('new_torrents', sys.argv[1])
            nt = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(nt)
            nt.ISO_DIR, nt.FAIL_FILE, nt.LOCK_FILE = (
                Path(sys.argv[2]) / name for name in ('Downloads', 'failures.json', 'lock'))
            nt.RUN_LIMIT = float(sys.argv[3]) or nt.RUN_LIMIT
            nt._load_transmission_inventory = lambda: nt.TransmissionInventory(frozenset(), ())
            def check(self):
            @CHECK@
            nt.ArchChecker.check = check
            sys.exit(nt.main(['arch', '--verbose']))
        """).replace('@CHECK@', textwrap.indent(textwrap.dedent(check).strip(), '    '))
        options.setdefault('stderr', subprocess.DEVNULL)
        process = subprocess.Popen(
            [sys.executable, '-B', '-c', program, str(SCRIPT_PATH), str(root), str(limit or 0)],
            stdout=subprocess.PIPE, text=True, **options)

        def end():
            if process.poll() is None:
                process.kill()
                process.communicate()

        self.addCleanup(end)
        return process

    def test_lock_held_by_another_open_prevents_run(self):
        """A distinct open() of the lock file already holding flock() must
        make main() return 1 without touching ISO_DIR or querying Transmission --
        two separate open() calls on the same file conflict via flock()
        even within one process (verified directly: this isn't relying on
        an assumption about cross-process semantics)."""
        lock_path = self.tmp / 'lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder_fd = open(lock_path, 'w')
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        holder_fd.write('4242')
        holder_fd.flush()
        try:
            # Deliberately do NOT create iso_dir -- if main()
            # incorrectly proceeded past the lock check, it would fail for
            # a DIFFERENT reason (missing ISO_DIR) and still return 1,
            # which would make this test pass for the wrong reason. Check
            # stdout instead to confirm it's actually the lock message.
            buf = io.StringIO()
            with patch('sys.stdout', buf):
                ret = self._run_main()
            self.assertEqual(ret, 1)
            self.assertIn('another instance is already running', buf.getvalue())
            self.assertEqual(lock_path.read_text(), '4242')
            self.query.assert_not_called()
        finally:
            holder_fd.close()

    def test_acquired_lock_replaces_a_longer_stale_pid_before_running_checks(self):
        lock_path = self.tmp / 'lock'
        lock_path.write_text('99999999999999999999')
        seen = []

        def record_pid(args):
            seen.append(lock_path.read_text())
            return 0

        with patch.object(nt, '_run', side_effect=record_pid):
            self.assertEqual(self._run_main(), 0)
        expected = str(nt.os.getpid())
        self.assertEqual(seen, [expected])
        self.assertEqual(lock_path.read_text(), expected)

    def test_lock_released_after_clean_run_allows_next_invocation(self):
        """The lock must not leak past a single run -- a second, later
        invocation needs to succeed normally once the first has finished."""
        self.iso_dir.mkdir()

        def noop_run(self_inner):
            return set()

        checker_patches = [patch.object(cls, 'run', noop_run) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            first = self._run_main()
            second = self._run_main()
        finally:
            for p in checker_patches:
                p.stop()

        self.assertEqual(first, 0)
        self.assertEqual(second, 0)

    def test_lock_prevents_concurrent_run_across_real_processes(self):
        """End-to-end confirmation with an actual separate OS process
        holding the lock, not just a second file descriptor in this same
        test process -- the scenario this exists for (a real overlapping
        invocation) rather than just the mechanism in isolation."""
        lock_path = self.tmp / 'lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([
            sys.executable, '-c',
            'import fcntl, time, sys\n'
            'f = open(sys.argv[1], "w")\n'
            'fcntl.flock(f, fcntl.LOCK_EX)\n'
            'time.sleep(5)\n',
            str(lock_path),
        ])
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                probe = open(lock_path, 'a')
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
                except BlockingIOError:
                    break  # the child process now holds the lock
                finally:
                    probe.close()
                time.sleep(0.05)
            else:
                self.fail('child process never acquired the lock in time')

            # As above, only the message tells this from the missing ISO_DIR.
            buf = io.StringIO()
            with patch('sys.stdout', buf):
                ret = self._run_main()
            self.assertEqual(ret, 1)
            self.assertIn('another instance is already running', buf.getvalue())
            self.query.assert_not_called()
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_missing_iso_dir_returns_1(self):
        ret = self._run_main()
        self.assertEqual(ret, 1)
        self.query.assert_not_called()

    def test_missing_status_file_does_not_block_the_checker(self):
        self.iso_dir.mkdir()
        with patch.object(nt.ArchChecker, 'check') as check:
            self.assertEqual(self._run_main(argv=['arch']), 0)
        check.assert_called_once()
        self.query.assert_called_once()
        self.assertFalse((self.iso_dir / 'status.txt').exists())

    def test_empty_or_corrupt_status_file_is_ignored(self):
        self.iso_dir.mkdir()
        for content in (b'', b'not a status report', b'\xff'):
            with self.subTest(content=content):
                (self.iso_dir / 'status.txt').write_bytes(content)
                self.query.reset_mock()
                with patch.object(nt.ArchChecker, 'check') as check:
                    self.assertEqual(self._run_main(argv=['arch']), 0)
                check.assert_called_once()
                self.query.assert_called_once()

    def test_failed_inventory_aborts_before_checkers_and_state_changes(self):
        self.iso_dir.mkdir()
        valid = json.dumps({'result': 'success', 'arguments': {'torrents': []}})
        cases = [
            (FileNotFoundError('transmission-remote missing'), 0, valid, ''),
            (PermissionError('transmission-remote not executable'), 0, valid, ''),
            (subprocess.TimeoutExpired('transmission-remote', nt.TRANSMISSION_TIMEOUT), 0, valid, ''),
            (UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid byte'), 0, '', ''),
            (None, 17, valid, 'Connection refused\nsecond line'),
            (None, 0, '', ''),
            (None, 0, '{"result":', ''),
            (None, 0, json.dumps({'result': 'permission denied'}), ''),
            (None, 0, json.dumps({'jsonrpc': '2.0', 'error': {'message': 'failed\n' * 100}}), ''),
            (None, 0, json.dumps({'jsonrpc': '2.0', 'result': {'torrents': [
                {'name': 'valid.iso'}, {'name': None},
            ]}}), ''),
        ]
        for error, code, stdout, stderr in cases:
            with self.subTest(error=error, code=code, stdout=stdout):
                self.query.reset_mock()
                self.query.side_effect = error
                self.query.return_value = subprocess.CompletedProcess(
                    [], code, stdout=stdout, stderr=stderr)
                out = io.StringIO()
                with patch.object(nt.ArchChecker, 'run') as run, \
                     patch.object(nt, 'FailureTracker') as tracker, \
                     patch('sys.stdout', out):
                    self.assertEqual(self._run_main(argv=['arch']), 1)
                run.assert_not_called()
                tracker.assert_not_called()
                self.query.assert_called_once()
                self.assertFalse((self.tmp / 'failures.json').exists())
                lines = out.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith('ERROR:transmission: '))
                self.assertLessEqual(len(lines[0]), len('ERROR:transmission: ') + 300)

    def test_one_inventory_query_supplies_the_same_snapshot_to_all_checkers(self):
        self.iso_dir.mkdir()
        names = ('arch.iso', 'Fedora shared directory', 'image<&>é.iso')
        refusal = 'Requested download is not authorized for use with this tracker.'
        self.query.return_value.stdout = json.dumps({
            'jsonrpc': '2.0', 'result': {'torrents': [
                {'id': 5 + i, 'name': name, 'error': 2 if name == names[1] else 0,
                 'error_string': refusal if name == names[1] else ''}
                for i, name in enumerate(names)]},
        })
        snapshots = []

        def check(c):
            snapshots.append((c._known_torrents, c._torrent_states))
            c.check_iso(names[0])
            c.check_dir(names[1])
            c.check_iso(names[2])

        checker_patches = [patch.object(cls, 'check', check) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            self.assertEqual(self._run_main(), 0)
        finally:
            for p in checker_patches:
                p.stop()
        self.query.assert_called_once()
        self.assertEqual(len(snapshots), len(nt.CHECKERS))
        self.assertEqual(snapshots[0], (frozenset(names), (
            nt.TorrentState(names[1], 2, refusal, 6), nt.TorrentState(names[0], 0, '', 5),
            nt.TorrentState(names[2], 0, '', 7))))
        self.assertTrue(all(known is snapshots[0][0] and states is snapshots[0][1]
                            for known, states in snapshots))
        self.assertFalse((self.iso_dir / 'status.txt').exists())

    def test_undecodable_tracker_text_neither_stops_the_run_nor_its_output(self):
        """One tracker answering in Latin-1 used to cost every check. Now
        only an RPC error does that, whatever bytes it has, and like any
        alert it has to get through a stdout that only takes UTF-8."""
        self.iso_dir.mkdir()
        reply = b''

        def run(command, **options):
            return subprocess.CompletedProcess(command, 0, stderr='', stdout=(
                reply.decode(options['encoding'], options['errors'])))

        self.query.side_effect = run
        for reply, expected in (
                (b'{"jsonrpc": "2.0", "result": {"torrents": [{"id": 1, "name": "arch.iso", '
                 b'"error": 2, "error_string": "refus\xe9"}]}}', (0, b'')),
                (b'{"jsonrpc": "2.0", "error": {"message": "refus\xe9"}}',
                 (1, b'ERROR:transmission: Transmission RPC error: refus\\udce9\n'))):
            with self.subTest(reply=reply):
                out = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True)
                with patch('sys.stdout', out), \
                     patch.object(nt.ArchChecker, 'check', lambda c: c.check_iso('arch.iso')):
                    code = self._run_main(argv=['arch'])
                self.assertEqual((code, out.buffer.getvalue()), expected)

    def test_refusal_keeps_alerting_through_a_transmission_restart(self):
        """End to end: the restart takes the error out of the list, but the
        alert that has been raised for days goes on, without a run that
        looks like a recovery, and through a run without an answer. It ends
        when the tracker accepts the torrent."""
        self.iso_dir.mkdir()
        name, refusal = 'debian-13.8.0-amd64-netinst.iso', 'torrent not found'
        refused, silent = (refusal,), ('Tracker did not respond', False, True)
        accepted = ('Success', True, False)
        daemon = FakeTransmission(self)

        def transmission_remote(command, **options):
            if '--list' not in command:
                return daemon.transmission_remote(command, **options)
            daemon.hold(31, refused, answer, age=None if restarted else 3600)
            return subprocess.CompletedProcess(command, 0, stderr='', stdout=json.dumps(
                {'jsonrpc': '2.0', 'result': {'torrents': [
                    {'id': 31, 'name': name, 'error': 0 if restarted else 2,
                     'error_string': '' if restarted else refusal}]}}))

        daemon.run.side_effect = transmission_remote
        (self.tmp / 'failures.json').write_text(json.dumps({f'Tracker:{name}': 70}))
        outputs = []
        for restarted, answer in ((False, refused), (True, refused), (True, silent),
                                  (False, refused), (True, accepted)):
            out = io.StringIO()
            with patch('sys.stdout', out):
                outputs.append((self._run_main(argv=['tracker']), out.getvalue()))
        self.assertEqual(outputs, [
            (1, f'TRACKER:{name}: {refusal} (71 consecutive runs)\n'),
            (1, f'TRACKER:{name}: {refusal} (72 consecutive runs)\n'),
            (1, f'TRACKER:{name}: refused (72 consecutive runs, then no answer)\n'),
            (1, f'TRACKER:{name}: {refusal} (73 consecutive runs)\n'),
            (0, '')])
        self.assertEqual(json.loads((self.tmp / 'failures.json').read_text()), {})

    def test_alerts_survive_a_display_that_fails_at_any_point(self):
        """Up to and including the blank line that sets them apart."""
        self.iso_dir.mkdir()

        def run(stderr):
            out = io.StringIO()
            with patch('sys.stdout', out), patch('sys.stderr', stderr), \
                 patch.object(nt.StatusDisplay, '_refresh_loop'), \
                 patch.object(nt.ArchChecker, 'check', lambda c: c.alert('NEW:arch')):
                code = self._run_main(argv=['arch', '--verbose'])
                if sys.stderr is not stderr:
                    sys.stderr.close()
            return code, out.getvalue()

        working = _BrokenStderr(writes=10_000)
        self.assertEqual(run(working), (1, 'NEW:arch\n'))
        self.assertTrue(working.getvalue().endswith('\n\n'))
        for writes in range(10_000 - working.writes_left):
            with self.subTest(writes=writes):
                self.assertEqual(run(_BrokenStderr(writes)), (1, 'NEW:arch\n'))

    def test_closed_stderr_costs_neither_alerts_nor_counts_nor_the_exit_code(self):
        """`--verbose 2>&1 >alerts | head` in a real process, because what
        Python does with an unusable stderr at exit is part of it. The
        pipe's reader is gone before the display writes its first line. The
        display isn't plain ASCII, so what replaces stderr has to take that
        in any locale, as stderr itself does."""
        ascii_locale = {**os.environ, 'LC_ALL': 'C', 'PYTHONUTF8': '0',
                        'PYTHONCOERCECLOCALE': '0'}
        for alerts in ([], ['NEW:Arch-2026.12.01', 'STALE:archlinux.iso']):
            with self.subTest(alerts=alerts):
                root = self.tmp / str(len(alerts))
                reader, stderr = os.pipe()
                os.close(reader)
                try:
                    process = self._start_process(root, f"""
                        self._failures.increment('Arch')
                        self.updates.update({alerts})
                    """, stderr=stderr, env=ascii_locale)
                finally:
                    os.close(stderr)
                output, _ = process.communicate(timeout=30)
                self.assertEqual((process.returncode, output.splitlines()),
                                 (1 if alerts else 0, alerts))
                self.assertEqual(json.loads((root / 'failures.json').read_text()), {'Arch': 1})

    def test_a_stuck_run_is_stopped_and_says_where(self):
        """However it is stuck: waiting, which leaves other threads alone,
        or in a regular expression, which doesn't. Nothing but a real
        process shows whether it ends, and frees the lock."""
        stuck = {'waiting': 'time.sleep(600)',
                 'matching': "re.fullmatch(r'(a+)+b', 'a' * 64)"}
        processes = {name: self._start_process(self.tmp / name, source, limit=0.5)
                     for name, source in stuck.items()}
        for name, process in processes.items():
            with self.subTest(name):
                output, _ = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 1, output)
                self.assertTrue(output.startswith('Timeout (0:00:00.500000)!'), output)
                self.assertIn(' in check\n', output)
                with open(self.tmp / name / 'lock', 'a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_time_limit_only_applies_while_a_run_holds_the_lock(self):
        for outcome in (0, 1, RuntimeError('boom')):
            with self.subTest(outcome=outcome), \
                 patch('faulthandler.dump_traceback_later') as start, \
                 patch('faulthandler.cancel_dump_traceback_later') as cancel:

                def run(args):
                    start.assert_called_once_with(30 * 60, exit=True, file=sys.__stdout__)
                    cancel.assert_not_called()
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                with patch.object(nt, '_run', side_effect=run):
                    if isinstance(outcome, Exception):
                        with self.assertRaises(RuntimeError):
                            self._run_main()
                    else:
                        self.assertEqual(self._run_main(), outcome)
                cancel.assert_called_once_with()
        with open(self.tmp / 'lock', 'a') as lock, patch('sys.stdout', io.StringIO()), \
             patch('faulthandler.dump_traceback_later') as start:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self._run_main(), 1)
        start.assert_not_called()

    def test_tracker_refusal_alerts_through_main_on_the_third_refusal(self):
        """End to end, in the legacy envelope's spelling: refusals are
        counted in the failures file across runs, skipping a run that got
        no answer, alert on the third, and stop once the tracker accepts
        the torrent again, in the same run."""
        self.iso_dir.mkdir()
        name = 'Fedora-Scientific_KDE-Live-x86_64-45'
        refusal = 'Requested download is not authorized for use with this tracker.'
        refused, silent = (refusal,), ('Tracker did not respond', False, True)
        accepted = ('Success', True, False)
        daemon = FakeTransmission(self)
        daemon.modern = False

        def transmission_remote(command, **options):
            if '--list' not in command:
                return daemon.transmission_remote(command, **options)
            daemon.calls.append(command[1:])
            daemon.hold(31, refused, answer)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(
                {'result': 'success', 'arguments': {'torrents': [
                    {'id': 31, 'name': name, 'error': 2, 'errorString': refusal},
                    {'id': 32, 'name': 'arch.iso', 'error': 0, 'errorString': ''},
                ]}}), stderr='')

        daemon.run.side_effect = transmission_remote
        outputs = []
        for answer in (refused, refused, silent, refused, accepted):
            out = io.StringIO()
            with patch('sys.stdout', out):
                outputs.append((self._run_main(argv=['tracker']), out.getvalue()))
        self.assertEqual(outputs, [
            (0, ''), (0, ''), (0, ''),
            (1, f'TRACKER:{name}: {refusal} (3 consecutive runs)\n'),
            (0, ''),
        ])
        self.assertEqual(json.loads((self.tmp / 'failures.json').read_text()), {})
        self.assertEqual(daemon.calls, [
            ['--json', '--list'],
            ['--torrent', '31', '--reannounce'],
            ['--json', '--torrent', '31', '--info-trackers'],
            ['--json', '--torrent', '31', '--info-trackers'],
        ] * 5)

    def test_missing_rsync_returns_1(self):
        """When rsync is not installed, main() bails out and returns 1."""
        self.iso_dir.mkdir()
        ret = self._run_main(rsync_present=False)
        self.assertEqual(ret, 1)
        self.query.assert_not_called()

    def test_non_debian_checker_does_not_require_rsync(self):
        self.iso_dir.mkdir()
        with patch.object(nt.ArchChecker, 'check') as check:
            ret = self._run_main(rsync_present=False, argv=['arch'])
        self.assertEqual(ret, 0)
        check.assert_called_once()

    def test_debian_only_run_requires_rsync_before_network_work(self):
        self.iso_dir.mkdir()
        with patch.object(nt.DebianChecker, 'check') as check:
            ret = self._run_main(rsync_present=False, argv=['debian'])
        self.assertEqual(ret, 1)
        check.assert_not_called()

    def test_clean_run_returns_0(self):
        """When all checkers produce no alerts, main() returns 0."""
        self.iso_dir.mkdir()

        def noop_run(self_inner):
            return set()

        checker_patches = [patch.object(cls, 'run', noop_run) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            ret = self._run_main()
        finally:
            for p in checker_patches:
                p.stop()

        self.assertEqual(ret, 0)

    def test_alerts_produce_nonzero_exit(self):
        """When checkers return alerts, main() returns 1."""
        self.iso_dir.mkdir()

        def alert_run(self_inner):
            return {'NEW:something'}

        checker_patches = [patch.object(cls, 'run', alert_run) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            ret = self._run_main()
        finally:
            for p in checker_patches:
                p.stop()

        self.assertEqual(ret, 1)

    def test_one_checker_crashing_does_not_abort_the_run(self):
        """An unexpected exception in one checker's check() (patched here,
        not run() -- the real, unpatched run() is what contains the fix)
        must not crash main() or prevent it from finishing cleanly."""
        self.iso_dir.mkdir()

        def ok_check(self_inner):
            pass  # no alerts

        def raise_check(self_inner):
            raise RuntimeError('boom')

        checker_patches = [patch.object(cls, 'check', ok_check) for cls in nt.CHECKERS[1:]]
        checker_patches.append(patch.object(nt.CHECKERS[0], 'check', raise_check))
        for p in checker_patches:
            p.start()
        try:
            ret = self._run_main()  # must not raise
        finally:
            for p in checker_patches:
                p.stop()

        # Non-zero because of the crashing checker's own EXCEPTION: alert,
        # not because main() itself blew up.
        self.assertEqual(ret, 1)

    def test_state_save_failure_reports_existing_alerts_and_closes_display(self):
        self.iso_dir.mkdir()
        for error in (PermissionError('read-only state'), OSError('disk full')):
            for existing_alert in (False, True):
                with self.subTest(error=error, alert=existing_alert):
                    display = MagicMock()
                    output = io.StringIO()

                    def check(c):
                        if existing_alert:
                            c.alert('NEW:important-release')

                    with patch.object(nt.ArchChecker, 'check', check), \
                         patch.object(nt.FailureTracker, 'save', side_effect=error), \
                         patch.object(nt, 'StatusDisplay', return_value=display), \
                         patch('sys.stdout', output), patch('sys.stderr', io.StringIO()):
                        ret = self._run_main(argv=['arch', '--verbose'])
                    self.assertEqual(ret, 1)
                    self.assertIn('ERROR:failure-state:', output.getvalue())
                    self.assertEqual('NEW:important-release' in output.getvalue(),
                                     existing_alert)
                    display.close.assert_called_once()

    def test_clean_run_with_display_has_no_trailing_blank_line(self):
        """With the live status display active (--verbose forces it even
        without a real tty) and zero alerts, there's nothing for a
        separator blank line to separate the status board from — it
        shouldn't be there."""
        self.iso_dir.mkdir()

        def noop_run(self_inner):
            return set()

        checker_patches = [patch.object(cls, 'run', noop_run) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            buf = io.StringIO()
            with patch('sys.stderr', buf):
                ret = self._run_main(argv=['--verbose'])
        finally:
            for p in checker_patches:
                p.stop()

        self.assertEqual(ret, 0)
        self.assertFalse(
            buf.getvalue().endswith('\n\n'),
            f'Unexpected trailing blank line: {buf.getvalue()!r}',
        )

    def test_alerts_run_with_display_still_separates_alerts(self):
        """With the display active and real alerts, the status board
        should still get a blank line separating it from the alert list
        that follows on stdout."""
        self.iso_dir.mkdir()

        def alert_run(self_inner):
            return {'NEW:something'}

        checker_patches = [patch.object(cls, 'run', alert_run) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            buf = io.StringIO()
            with patch('sys.stderr', buf):
                ret = self._run_main(argv=['--verbose'])
        finally:
            for p in checker_patches:
                p.stop()

        self.assertEqual(ret, 1)
        self.assertTrue(
            buf.getvalue().endswith('\n\n'),
            f'Expected a separating blank line before the alerts: {buf.getvalue()!r}',
        )

    def test_help_exits_zero_and_lists_all_checkers(self):
        """--help prints usage plus the generated available-checkers
        list (one entry per CHECKERS element) and exits 0, argparse's
        convention for a successful help request."""
        buf = io.StringIO()
        with patch('sys.stdout', buf), \
             self.assertRaises(SystemExit) as cm:
            nt._parse_args(['--help'])
        self.assertEqual(cm.exception.code, 0)
        out = buf.getvalue()
        self.assertIn('usage:', out)
        for cls in nt.CHECKERS:
            self.assertIn(cls.__name__.removesuffix('Checker').lower(), out)

    def test_help_skips_the_inventory_query_and_lock(self):
        with patch('sys.stdout', io.StringIO()), self.assertRaises(SystemExit) as cm:
            self._run_main(argv=['--help'])
        self.assertEqual(cm.exception.code, 0)
        self.query.assert_not_called()
        self.assertFalse((self.tmp / 'lock').exists())

    def test_help_documents_down_alert_form(self):
        """--help is the only place the alert vocabulary is documented, so
        the DOWN:<domain> form (and the bare <domain> form body_ok() still
        raises) must be listed, or the first DOWN: alert is a mystery."""
        buf = io.StringIO()
        with patch('sys.stdout', buf), self.assertRaises(SystemExit):
            nt._parse_args(['--help'])
        out = buf.getvalue()
        self.assertIn('DOWN:<domain>', out)
        self.assertIn('consecutive-failure count', out)

    def test_help_documents_tracker_alert_form(self):
        buf = io.StringIO()
        with patch('sys.stdout', buf), self.assertRaises(SystemExit):
            nt._parse_args(['--help'])
        out = buf.getvalue()
        self.assertIn('TRACKER:<name>', out)
        self.assertIn('HTTP 5xx, 429 and 408 answers', out)
        self.assertIn('Runs that got no answer', out)
        self.assertIn(f'and {nt.FAIL_THRESHOLD} of those in a row end the alert', out)

    def test_unknown_checker_name_is_usage_error_before_lock(self):
        """An unknown checker name is a usage error (exit 2, valid
        selectors listed) and must be rejected before the lock is
        acquired -- a failed invocation must not create the lockfile."""
        buf = io.StringIO()
        with patch('sys.stderr', buf):
            ret = self._run_main(argv=['definitely-not-a-checker'])
        self.assertEqual(ret, 2)
        out = buf.getvalue()
        self.assertIn("unknown checker 'definitely-not-a-checker'", out)
        self.assertIn('choose from:', out)
        self.assertFalse((self.tmp / 'lock').exists())

    def test_resolve_checker_accepts_short_and_class_names(self):
        """The selector is case-insensitive and accepts the short name
        as well as the full class name; None selects the full suite."""
        for name in ('mint', 'Mint', 'MintChecker', 'MINTCHECKER'):
            self.assertIs(nt._resolve_checker(name), nt.MintChecker)
        self.assertIs(nt._resolve_checker(None), None)

    def test_resolve_checker_unknown_name_lists_valid_selectors(self):
        """The ValueError message must name every valid selector so the
        error alone tells the user what to type instead."""
        with self.assertRaises(ValueError) as cm:
            nt._resolve_checker('debian-edu')
        for cls in nt.CHECKERS:
            self.assertIn(
                cls.__name__.removesuffix('Checker').lower(), str(cm.exception))

    def test_single_checker_selector_runs_only_that_checker(self):
        """'mint' selects only MintChecker: no other checker's run() is
        invoked, and the selected checker's alerts still drive the exit
        code and the alert output."""
        self.iso_dir.mkdir()
        called: list[str] = []

        def run_for(cls):
            def run(self_inner):
                called.append(cls.__name__)
                if cls is nt.MintChecker:
                    return {'NEW:linuxmint-test.iso'}
                return set()
            return run

        checker_patches = [
            patch.object(cls, 'run', run_for(cls)) for cls in nt.CHECKERS]
        for p in checker_patches:
            p.start()
        try:
            out = io.StringIO()
            with patch('sys.stdout', out):
                ret = self._run_main(argv=['mint'])
        finally:
            for p in checker_patches:
                p.stop()

        self.assertEqual(ret, 1)
        self.assertEqual(called, ['MintChecker'])
        self.assertIn('NEW:linuxmint-test.iso', out.getvalue())


class TestSelfUpdate(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / 'new-torrents.py'
        self.original = b'# installed checker\n'
        self.target.write_bytes(self.original)
        self.target.chmod(0o755)
        # This is valid checker-shaped Python that would fail if validation
        # executed it. Updating must never run the downloaded code.
        self.source = (b'#!/usr/bin/env python3\n'
                       b'class Checker: pass\n'
                       b'def _parse_args(argv): pass\n'
                       b'def _run(args): return 0\n'
                       b'def main(argv=None): return 0\n'
                       b'raise RuntimeError("do not execute during update")\n')
        self.enterContext(patch.multiple(
            nt, __file__=str(self.target),
            LOCK_FILE=self.root / 'state' / 'lock',
            FAIL_FILE=self.root / 'state' / 'failures.json',
            ISO_DIR=self.root / 'missing-downloads'))
        self.enterContext(patch.object(nt, '_load_transmission_inventory',
            side_effect=AssertionError('self-update must not query Transmission')))
        self.commit = '0123456789abcdef0123456789abcdef01234567'
        self.enterContext(patch.object(nt, '_latest_commit', return_value=self.commit))

    def response(self, source=None, length=None):
        source = self.source if source is None else source
        response = http_response(source)
        response.headers['Content-Length'] = str(len(source) if length is None else length)
        return response

    def run_update(self, flag='--update'):
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        with patch('sys.stdout', self.stdout), patch('sys.stderr', self.stderr):
            return nt.main([flag])

    def assert_unchanged(self):
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_both_flags_update_atomically_preserve_mode_and_skip_host_setup(self):
        for flag, mode in (('-u', 0o755), ('--update', 0o640)):
            with self.subTest(flag=flag):
                self.target.write_bytes(self.original)
                self.target.chmod(mode)
                with self.target.open('rb') as reader, \
                        patch('urllib.request.urlopen', return_value=self.response()) as download, \
                        patch.object(nt, '_run') as run, \
                        patch('fcntl.flock') as flock, patch('shutil.which') as which:
                    self.assertEqual(self.run_update(flag), 0, self.stderr.getvalue())
                    self.assertEqual(reader.read(), self.original)
                download.assert_called_once_with(
                    nt.UPDATE_URL.format(commit=self.commit), timeout=30)
                run.assert_not_called()
                flock.assert_not_called()
                which.assert_not_called()
                self.assertEqual(self.target.read_bytes(), self.source)
                self.assertEqual(self.target.stat().st_mode & 0o777, mode)
                self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_identical_download_does_not_replace_the_script(self):
        self.target.write_bytes(self.source)
        with patch('urllib.request.urlopen', return_value=self.response()), \
                patch('os.replace') as replace:
            self.assertEqual(self.run_update(), 0)
        replace.assert_not_called()
        self.assertIn('already up to date', self.stdout.getvalue())

    def test_command_line_argv_runs_the_update(self):
        with patch('sys.argv', [str(self.target), '-u']), \
                patch('urllib.request.urlopen', return_value=self.response()), \
                patch('sys.stdout', io.StringIO()):
            self.assertEqual(nt.main(), 0)
        self.assertEqual(self.target.read_bytes(), self.source)

    def test_download_without_a_valid_content_length_is_refused(self):
        responses = [http_response(self.source)]  # header absent
        for length in ('', '-1', '+%d' % len(self.source), '0x10', '1e3'):
            responses.append(self.response(length=length))
        for response in responses:
            with self.subTest(length=response.headers.get('Content-Length')), \
                    patch('urllib.request.urlopen', return_value=response):
                self.assertEqual(self.run_update(), 1)
                self.assertIn('no valid Content-Length', self.stderr.getvalue())
                self.assert_unchanged()

    def test_checker_cut_before_its_main_guard_is_refused(self):
        """The truncation the length check exists for: losing only the
        trailing __main__ block leaves Python that parses and defines every
        entry point, so validation alone would install a script that exits
        0 on every cron run without checking anything."""
        full = SCRIPT_PATH.read_bytes()
        cut = full[:full.rindex(b"\nif __name__ == '__main__':") + 1]
        tree = ast.parse(cut)
        self.assertTrue({'main', '_parse_args', '_run'} <= {
            node.name for node in tree.body if isinstance(node, ast.FunctionDef)})
        cases = [
            # A close-delimited body that ends early looks complete.
            (b'Connection: close\r\n', 'no valid Content-Length'),
            (f'Content-Length: {len(full)}\r\n'.encode(), 'incomplete download'),
        ]
        for headers, message in cases:
            with self.subTest(headers=headers), \
                    patch('urllib.request.urlopen',
                          return_value=http_wire_response(cut, headers)):
                self.assertEqual(self.run_update(), 1)
                self.assertIn(message, self.stderr.getvalue())
                self.assert_unchanged()

    def test_update_through_a_symlink_preserves_the_link(self):
        link = self.root / 'linked-checker'
        link.symlink_to(self.target.name)
        with patch.object(nt, '__file__', str(link)), \
                patch('urllib.request.urlopen', return_value=self.response()):
            self.assertEqual(self.run_update(), 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), self.source)
        self.assertEqual(self.target.read_bytes(), self.source)

    def test_network_and_http_errors_preserve_the_installed_script(self):
        errors = [urllib.error.URLError('connection failed'),
                  urllib.error.HTTPError(nt.UPDATE_URL, 404, 'Not Found', {}, None),
                  TimeoutError('timed out'), http.client.IncompleteRead(b'partial')]
        for error in errors:
            with self.subTest(error=error), \
                    patch('urllib.request.urlopen', side_effect=error):
                self.assertEqual(self.run_update(), 1)
                self.assertIn('update failed', self.stderr.getvalue())
                self.assert_unchanged()

    def test_invalid_or_unrelated_python_preserves_the_installed_script(self):
        for source in (b'', b'<html>error</html>', b'def main(:\n',
                       b'print("unrelated script")\n',
                       self.source.replace(b'class Checker: pass\n', b''),
                       self.source.replace(b'def _run(args): return 0\n', b''),
                       self.source + b'return\n'):
            with self.subTest(source=source), \
                    patch('urllib.request.urlopen', return_value=self.response(source)):
                self.assertEqual(self.run_update(), 1)
                self.assert_unchanged()

    def test_incomplete_or_oversized_download_preserves_the_installed_script(self):
        # Too long by one byte, but otherwise a valid script.
        padding = b'#' * (nt.MAX_UPDATE_BYTES + 1 - len(self.source))
        for source, length, message in (
                (self.source, len(self.source) + 10, 'incomplete download'),
                (self.source, 'invalid', 'no valid Content-Length'),
                (self.source + padding, None, 'exceeds the 2 MiB size limit')):
            with self.subTest(length=length), \
                    patch('urllib.request.urlopen', return_value=self.response(source, length)):
                self.assertEqual(self.run_update(), 1)
                self.assertIn(message, self.stderr.getvalue())
                self.assert_unchanged()
        with patch('urllib.request.urlopen',
                   return_value=self.response(self.source + padding[1:])):
            self.assertEqual(self.run_update(), 0, self.stderr.getvalue())

    def test_real_http_premature_eof_is_rejected(self):
        headers = f'Content-Length: {len(self.source) + 10}\r\n'.encode()
        with patch('urllib.request.urlopen',
                   return_value=http_wire_response(self.source, headers)):
            self.assertEqual(self.run_update(), 1)
        self.assertIn('incomplete download', self.stderr.getvalue())
        self.assert_unchanged()

    def test_the_current_checker_is_accepted_as_an_update(self):
        source = SCRIPT_PATH.read_bytes()
        with patch('urllib.request.urlopen', return_value=self.response(source)):
            self.assertEqual(self.run_update(), 0, self.stderr.getvalue())
        self.assertEqual(self.target.read_bytes(), source)

    def test_write_or_replace_error_preserves_script_and_cleans_temporary(self):
        for operation in ('fchmod', 'fsync', 'replace'):
            with self.subTest(operation=operation), \
                    patch('urllib.request.urlopen', return_value=self.response()), \
                    patch.object(nt.os, operation, side_effect=PermissionError('denied')):
                self.assertEqual(self.run_update(), 1)
                self.assertIn('denied', self.stderr.getvalue())
                self.assert_unchanged()

    def test_temporary_creation_error_preserves_the_script(self):
        with patch('urllib.request.urlopen', return_value=self.response()), \
                patch.object(nt.tempfile, 'NamedTemporaryFile',
                             side_effect=PermissionError('directory is read-only')):
            self.assertEqual(self.run_update(), 1)
        self.assert_unchanged()

    def test_partial_write_error_preserves_script_and_cleans_temporary(self):
        create_temp = nt.tempfile.NamedTemporaryFile

        def interrupted_file(*args, **kwargs):
            stream = create_temp(*args, **kwargs)
            write = stream.write

            def fail_after_partial_write(source):
                write(source[:5])
                raise OSError('write interrupted')

            stream.write = fail_after_partial_write
            return stream

        with patch('urllib.request.urlopen', return_value=self.response()), \
                patch.object(nt.tempfile, 'NamedTemporaryFile', side_effect=interrupted_file):
            self.assertEqual(self.run_update(), 1)
        self.assertIn('write interrupted', self.stderr.getvalue())
        self.assert_unchanged()

    def test_cleanup_error_is_reported_without_losing_the_update_error(self):
        with patch('urllib.request.urlopen', return_value=self.response()), \
                patch('os.replace', side_effect=PermissionError('replace denied')), \
                patch.object(Path, 'unlink', side_effect=PermissionError('cleanup denied')):
            self.assertEqual(self.run_update(), 1)
        self.assertIn('replace denied', self.stderr.getvalue())
        self.assertIn('could not remove temporary update', self.stderr.getvalue())
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_update_rejects_other_arguments_before_downloading_or_creating_state(self):
        for argv in (['--update', '--verbose'], ['--update', 'mint'],
                     ['arch', '-u'], ['-u', '--update'], ['--update', '--update']):
            with self.subTest(argv=argv), patch('urllib.request.urlopen') as download, \
                    patch('sys.stderr', io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    nt.main(argv)
                self.assertEqual(error.exception.code, 2)
                self.assertIn('must be used on its own', stderr.getvalue())
                download.assert_not_called()
                self.assert_unchanged()

    def test_help_lists_both_update_flags_without_downloading_or_creating_state(self):
        with patch('sys.stdout', io.StringIO()) as stdout, \
                patch('urllib.request.urlopen') as download:
            with self.assertRaises(SystemExit) as error:
                nt.main(['--help'])
        self.assertEqual(error.exception.code, 0)
        self.assertIn('-u, --update', stdout.getvalue())
        download.assert_not_called()
        self.assert_unchanged()


class TestUpdateCommit(unittest.TestCase):
    """--update installs the latest commit on main, not the copy of the
    branch that GitHub keeps serving for a few minutes after a push."""

    COMMIT = 'a' * 39 + '1'

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.target = self.tmp / 'new-torrents.py'
        self.installed = SCRIPT_PATH.read_bytes()
        self.target.write_bytes(self.installed)
        self.enterContext(patch.object(nt, '__file__', str(self.target)))

    def _update(self, commit_reply, script=b''):
        """Run --update against a GitHub that answers like this. Returns
        its exit code and messages, and the URLs it asked for."""
        requests = []

        def urlopen(request, timeout):
            self.assertEqual(timeout, 30)
            if isinstance(request, str):
                requests.append(request)
                response = http_response(script)
                response.headers['Content-Length'] = str(len(script))
                return response
            requests.append(request.full_url)
            self.assertEqual(request.get_header('Accept'), 'application/vnd.github.sha')
            if isinstance(commit_reply, Exception):
                raise commit_reply
            return io.BytesIO(commit_reply)

        with patch('urllib.request.urlopen', side_effect=urlopen), \
             patch('sys.stdout', io.StringIO()) as out, patch('sys.stderr', out):
            return nt.main(['--update']), out.getvalue(), requests

    def test_downloads_the_commit_main_is_at(self):
        pushed = self.installed + b'# the latest fix\n'
        code, output, requests = self._update(self.COMMIT.encode(), pushed)
        self.assertEqual(code, 0, output)
        url = f'https://raw.githubusercontent.com/jimbair/mirror/{self.COMMIT}/new-torrents.py'
        self.assertEqual(requests, [
            'https://api.github.com/repos/jimbair/mirror/commits/main', url])
        self.assertIn(url, output)
        self.assertEqual(self.target.read_bytes(), pushed)

    def test_nothing_is_downloaded_without_knowing_the_commit(self):
        limited = urllib.error.HTTPError(
            nt.UPDATE_COMMIT_URL, 403, 'rate limit exceeded', {}, io.BytesIO(b''))
        self.addCleanup(limited.close)
        for reply, message in (
                (limited, 'HTTP Error 403: rate limit exceeded'),
                (urllib.error.URLError('no route'), 'no route'),
                (b'', 'no commit ID'), (self.COMMIT[:-1].encode(), 'no commit ID'),
                (self.COMMIT.encode() + b'0', 'no commit ID'), (b'\xff' * 40, 'no commit ID'),
                (b'{"sha": "' + self.COMMIT.encode() + b'"}', 'no commit ID'),
                (b'../../someone/else/' + b'a' * 21, 'no commit ID')):
            with self.subTest(reply=reply):
                code, output, requests = self._update(reply)
                self.assertEqual((code, len(requests)), (1, 1))
                self.assertIn('update failed: ', output)
                self.assertIn(message, output)
                self.assertEqual(self.target.read_bytes(), self.installed)


class TestVerKey(unittest.TestCase):

    def test_major_version_ordering(self):
        # Sanity check: different majors sort correctly across a realistic range
        versions = ['9.3', '10.0', '9.4', '8.10']
        self.assertEqual(
            sorted(versions, key=nt.ver_key),
            ['8.10', '9.3', '9.4', '10.0'],
        )

    def test_minor_version_sorts_numerically_not_lexicographically(self):
        # String sort would wrongly place '8.9' after '8.10' since '9' > '1'.
        # ver_key converts components to integers so 8.9 < 8.10 as expected.
        versions = ['8.10', '8.9', '9.0']
        self.assertEqual(
            sorted(versions, key=nt.ver_key),
            ['8.9', '8.10', '9.0'],
        )

    def test_date_versions(self):
        dates = ['2024.01.01', '2025.06.01', '2024.12.31']
        self.assertEqual(
            sorted(dates, key=nt.ver_key),
            ['2024.01.01', '2024.12.31', '2025.06.01'],
        )

    def test_single_component(self):
        self.assertEqual(nt.ver_key('42'), (42,))


class TestUpstreamFixtures(unittest.TestCase):
    """Captured upstream structure complements focused synthetic cases."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.iso_dir = Path(self.tmp.name)

    def _fixture(self, filename):
        return (Path(__file__).parent / 'fixtures' / filename).read_text(encoding='utf-8')

    def test_mint_multiple_supported_releases_and_lmde(self):
        current = 'linuxmint-22.3-cinnamon-64bit.iso'
        (self.iso_dir / current).write_bytes(b'x')
        c = make_checker(nt.MintChecker, self.iso_dir, current)
        current_isos = [f'linuxmint-22.3-{edition}-64bit.iso'
                        for edition in ('cinnamon', 'mate', 'xfce')]
        pages = {
            'https://pub.linuxmint.io/stable/':
                '<a href="21.3/">21.3/</a><a href="22/">22/</a>'
                '<a href="22.3/">22.3/</a>',
            'https://pub.linuxmint.io/stable/22.3/':
                ''.join(f'<a href="{name}">{name}</a>' for name in current_isos),
            'https://linuxmint.com/download_all.php':
                self._fixture('mint-supported.html'),
        }

        def fetch(url, name):
            c._page = pages[url] + _PAD
            return True

        c.fetch = fetch
        c.check()
        self.assertEqual(c.updates, {'NEW:Linux-Mint-21.3', 'NEW:Linux-Mint-22',
                                    'NEW:' + current_isos[1], 'NEW:' + current_isos[2]})

    def test_ubuntu_support_tables_and_blank_point_release_cells(self):
        c = make_checker(nt.UbuntuChecker, self.iso_dir)
        c._page = self._fixture('ubuntu-schedule.html')
        data = c._parse_schedule()
        self.assertIsNotNone(data)
        self.assertEqual(c._eol_from(data, (2026, 11)), {'10.04', '25.10'})

    def test_fedora_stable_versions_and_beta(self):
        c = make_checker(nt.FedoraChecker, self.iso_dir)
        c.fetch = fake_fetch_fn(c, self._fixture('fedora-torrents.json'))
        c.check()
        self.assertEqual(c.updates, {'NEW:Fedora-43', 'NEW:Fedora-44', 'NEW:Fedora-45'})

    def test_proxmox_tracks_arm64_and_x86_64_downloads(self):
        c = make_checker(nt.ProxmoxChecker, self.iso_dir)
        c.fetch = fake_fetch_fn(c, self._fixture('proxmox-downloads.html'))
        c.check()
        self.assertEqual(c.updates, {'NEW:proxmox-ve_8.4-1', 'NEW:proxmox-ve_9.2-1',
                                    'NEW:proxmox-ve_9.2-1-arm64'})

    def test_arch_current_release_markup(self):
        c = make_checker(nt.ArchChecker, self.iso_dir)
        c.fetch = fake_fetch_fn(c, self._fixture('arch-download.html'))
        c.check()
        self.assertEqual(c.updates, {'NEW:Arch-2026.11.01'})

    def test_cachyos_encoded_torrent_properties(self):
        c = make_checker(nt.CachyChecker, self.iso_dir)
        c.fetch = fake_fetch_fn(c, self._fixture('cachyos-torrent-props.txt'))
        c.check()
        self.assertEqual(c.updates, {'NEW:cachyos-desktop-linux-260809.iso',
                                     'NEW:cachyos-handheld-linux-260628.iso'})


if __name__ == '__main__':
    unittest.main()
