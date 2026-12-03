#!/usr/bin/env python3
"""Exercise peer matching, rule building, and blocklist reloads safely.

A fake Transmission RPC stands in for the daemon. Reloads still serve the
real PeerGuardian payload from the script's temporary HTTP listener on
loopback, and the fake downloads it the way blocklist_update would.
"""

import base64
import contextlib
import fcntl
import importlib.util
import io
import os
import signal
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import request


SCRIPT = Path(__file__).resolve().parent.parent / 'transmission_aria2_autoban.py'
_spec = importlib.util.spec_from_file_location('transmission_aria2_autoban', SCRIPT)
autoban = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = autoban
_spec.loader.exec_module(autoban)



def ipv6_loopback_available():
    # Some CI containers run without IPv6, even on loopback.
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(('::1', 0))
    except OSError:
        return False
    return True


DEFAULT_URL = 'http://www.example.com/blocklist'
CUSTOM_URL = 'https://lists.example.org/level1.p2p'
LEFTOVER_URL = 'http://127.0.0.1:54321/blocklist'


def peer_id(prefix):
    raw = prefix.encode('ascii')
    return base64.b64encode(raw + b'x' * (20 - len(raw))).decode('ascii')


class FakeTransmission:
    """Minimal JSON-RPC 2.0 surface used by the script, with call history."""

    def __init__(self, blocklist_url=DEFAULT_URL, torrents=(), update_size=None,
                 fail_restore=False):
        self.blocklist_url = blocklist_url
        self.blocklist_enabled = False
        self.torrents = list(torrents)
        self.update_size = update_size
        self.fail_restore = fail_restore
        self.on_update = None
        self.served = None
        self.calls = []

    def call(self, method, params=None):
        params = params or {}
        self.calls.append((method, params))
        if method == 'session_get':
            return {'version': '4.1.4 (test)', 'rpc_version': 18,
                    'blocklist_url': self.blocklist_url,
                    'blocklist_enabled': self.blocklist_enabled}
        if method == 'torrent_get':
            return {'torrents': self.torrents}
        if method == 'session_set':
            if 'blocklist_url' in params:
                if self.fail_restore and self.served is not None:
                    raise RuntimeError('restore refused')
                self.blocklist_url = params['blocklist_url']
            if 'blocklist_enabled' in params:
                self.blocklist_enabled = params['blocklist_enabled']
            return {}
        if method == 'blocklist_update':
            if self.on_update:
                self.on_update()
            with request.urlopen(self.blocklist_url, timeout=5) as response:
                self.served = response.read().decode('ascii')
            size = self.update_size
            if size is None:
                size = len(self.served.splitlines())
            return {'blocklist_size': size}
        raise AssertionError(f'unexpected RPC method {method}')

    def methods(self):
        return [method for method, _params in self.calls]


class TestReloadBlocklist(unittest.TestCase):
    PAYLOAD = autoban.pg_payload({'192.0.2.7', '2001:db8:1:2::/64'})

    def _reload(self, fake, allow_existing_url=False):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            count = autoban.reload_blocklist(
                fake, self.PAYLOAD, '127.0.0.1', '127.0.0.1', 0, allow_existing_url)
        return count, stderr.getvalue()

    def test_default_url_is_replaced_temporarily_then_restored(self):
        fake = FakeTransmission()
        count, stderr = self._reload(fake)
        self.assertEqual(count, 2)
        self.assertEqual(stderr, '')
        self.assertEqual(fake.served, self.PAYLOAD.decode('ascii'))
        self.assertEqual(fake.blocklist_url, DEFAULT_URL)
        self.assertTrue(fake.blocklist_enabled)
        self.assertEqual(fake.methods(), [
            'session_get', 'session_set', 'blocklist_update', 'session_set', 'session_set'])

    @unittest.skipUnless(ipv6_loopback_available(), 'IPv6 loopback is unavailable')
    def test_ipv6_listener_serves_the_payload(self):
        # HTTPServer defaults to IPv4 sockets; an IPv6 --bind-address used to
        # fail with an address-family error before anything was served.
        fake = FakeTransmission()
        with contextlib.redirect_stderr(io.StringIO()):
            count = autoban.reload_blocklist(fake, self.PAYLOAD, '::1', '::1', 0, False)
        self.assertEqual(count, 2)
        self.assertEqual(fake.served, self.PAYLOAD.decode('ascii'))
        self.assertEqual(fake.blocklist_url, DEFAULT_URL)

    def test_custom_url_is_refused_without_changing_transmission(self):
        fake = FakeTransmission(blocklist_url=CUSTOM_URL)
        with self.assertRaisesRegex(RuntimeError, 'custom blocklist URL'):
            self._reload(fake)
        self.assertEqual(fake.methods(), ['session_get'])
        self.assertEqual(fake.blocklist_url, CUSTOM_URL)

    def test_allowed_custom_url_is_restored(self):
        fake = FakeTransmission(blocklist_url=CUSTOM_URL)
        count, _stderr = self._reload(fake, allow_existing_url=True)
        self.assertEqual(count, 2)
        self.assertEqual(fake.blocklist_url, CUSTOM_URL)

    def test_leftover_temporary_url_is_recovered_without_override(self):
        # An interrupted run left its dead loopback URL saved in Transmission.
        # Without recovery every later run refused, and --allow-existing-url
        # put the dead URL back again.
        fake = FakeTransmission(blocklist_url=LEFTOVER_URL)
        count, stderr = self._reload(fake)
        self.assertEqual(count, 2)
        self.assertIn('left by an interrupted run', stderr)
        self.assertIn(LEFTOVER_URL, stderr)
        self.assertEqual(fake.blocklist_url, '')
        self.assertTrue(fake.blocklist_enabled)

    def test_leftover_recovery_uses_the_configured_advertise_host(self):
        fake = FakeTransmission(blocklist_url='http://[::1]:41000/blocklist')
        with self.assertRaisesRegex(RuntimeError, 'custom blocklist URL'):
            self._reload(fake)
        self.assertTrue(autoban.is_leftover_url('http://[::1]:41000/blocklist', '::1'))
        self.assertTrue(autoban.is_leftover_url('http://Mirror.Local:41000/blocklist',
                                                'mirror.local'))

    def test_lookalike_urls_still_require_an_override(self):
        for url in ('http://127.0.0.1:54321/custom.p2p',
                    'http://lists.example.org:54321/blocklist',
                    'https://127.0.0.1:54321/blocklist',
                    'http://127.0.0.1/blocklist',
                    'http://127.0.0.1:54321/blocklist?list=level1',
                    'http://user@127.0.0.1:54321/blocklist',
                    'http://127.0.0.1:99999/blocklist'):
            with self.subTest(url=url):
                self.assertFalse(autoban.is_leftover_url(url, '127.0.0.1'))
                fake = FakeTransmission(blocklist_url=url)
                with self.assertRaisesRegex(RuntimeError, 'custom blocklist URL'):
                    self._reload(fake)
                self.assertEqual(fake.methods(), ['session_get'])

    def test_failed_update_restores_the_original_url(self):
        fake = FakeTransmission(update_size=0)
        with self.assertRaisesRegex(RuntimeError, 'no usable rules'):
            self._reload(fake)
        self.assertEqual(fake.blocklist_url, DEFAULT_URL)
        self.assertFalse(fake.blocklist_enabled)

    def test_failed_restore_warns_and_the_next_run_recovers(self):
        fake = FakeTransmission(fail_restore=True)
        _count, stderr = self._reload(fake)
        self.assertIn('Could not restore original blocklist URL', stderr)
        self.assertTrue(autoban.is_leftover_url(fake.blocklist_url, '127.0.0.1'))

        fake.fail_restore = False
        fake.served = None
        count, stderr = self._reload(fake)
        self.assertEqual(count, 2)
        self.assertIn('left by an interrupted run', stderr)
        self.assertEqual(fake.blocklist_url, '')

    def test_termination_during_update_restores_the_original_url(self):
        # Python's default SIGTERM action skips finally blocks; the installed
        # handlers turn it into SystemExit so the restore still runs.
        # raise_signal targets this thread and runs the handler before it
        # returns; os.kill could land on the listener thread and race.
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                previous = signal.getsignal(signum)
                self.addCleanup(signal.signal, signum, previous)
                autoban.install_signal_handlers()
                fake = FakeTransmission()
                fake.on_update = lambda: signal.raise_signal(signum)
                with self.assertRaises(SystemExit) as raised:
                    self._reload(fake)
                self.assertEqual(raised.exception.code, 128 + signum)
                self.assertEqual(fake.blocklist_url, DEFAULT_URL)
                self.assertFalse(fake.blocklist_enabled)


class TestRulesAndMatching(unittest.TestCase):
    def test_ipv6_addresses_are_promoted_to_their_64_at_the_threshold(self):
        prefix = '2001:db8:1:2::'
        addresses = {'192.0.2.7', *(f'{prefix}{n}' for n in range(1, 5))}
        rules, promoted = autoban.build_rules(addresses, 5)
        self.assertEqual(rules, addresses)
        self.assertEqual(promoted, {})

        addresses.add(f'{prefix}5')
        rules, promoted = autoban.build_rules(addresses, 5)
        self.assertEqual(rules, {'192.0.2.7', '2001:db8:1:2::/64'})
        self.assertEqual({str(net): n for net, n in promoted.items()},
                         {'2001:db8:1:2::/64': 5})

    def test_zero_threshold_disables_promotion(self):
        addresses = {f'2001:db8::{n}' for n in range(1, 10)}
        rules, promoted = autoban.build_rules(addresses, 0)
        self.assertEqual(rules, addresses)
        self.assertEqual(promoted, {})

    def test_peerguardian_payload_uses_sorted_start_end_ranges(self):
        payload = autoban.pg_payload({'2001:db8:1:2::/64', '198.51.100.9', '192.0.2.7'})
        self.assertEqual(payload.decode('ascii').splitlines(), [
            'peer-ban:192.0.2.7-192.0.2.7',
            'peer-ban:198.51.100.9-198.51.100.9',
            'peer-ban:2001:db8:1:2::-2001:db8:1:2:ffff:ffff:ffff:ffff',
        ])

    def test_matching_reasons(self):
        prefixes = {b'-GT0003-', b'-PC0200-'}
        cases = [
            ({'client_name': 'Aria2/1.37.0'}, {'client: Aria2/1.37.0'}),
            ({'client_name': 'Transmission 4.1.4', 'peer_id': peer_id('-GT0003-')},
             {'peer ID: -GT0003-'}),
            ({'client_name': '-PC0200-', 'peer_id': 'not base64!'},
             {'client ID: -PC0200-'}),
            ({'client_name': 'qBittorrent 5.0', 'peer_id': base64.b64encode(
                b'-GT0003-short').decode()}, set()),
            ({'client_name': 'qBittorrent 5.0', 'peer_id': peer_id('-qB5000-')}, set()),
            ({'client_name': None, 'peer_id': None}, set()),
        ]
        for peer, expected in cases:
            with self.subTest(peer=peer):
                self.assertEqual(
                    autoban.matching_reasons(peer, {'aria2/'}, prefixes), expected)

    def test_peer_id_prefixes_must_be_ascii_and_4_to_20_bytes(self):
        self.assertEqual(autoban.validate_peer_id_prefix('-XX1234-'), b'-XX1234-')
        for value in ('-X-', 'x' * 21, '-Ü1234-'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                autoban.validate_peer_id_prefix(value)


class TestStateFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autoban test ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_signatures_file_is_optional_and_typos_fail(self):
        missing = self.root / 'missing.txt'
        self.assertEqual(autoban.read_signatures(missing), (set(), set()))

        path = self.root / 'signatures.txt'
        path.write_text('# comment\n\nclient: Another/\npeer-id:-XX1234-\n')
        self.assertEqual(autoban.read_signatures(path), ({'Another/'}, {'-XX1234-'}))

        for text, message in (('clinet:Typo/\n', 'Unknown signature type'),
                              ('client:\n', 'Invalid signature'),
                              ('client: T \n', 'at least 4 characters'),
                              ('client:aria\npeer-id:-XX1234-\nclient:qB\n', 'line 3'),
                              ('peer-id -XX1234-\n', 'Invalid signature')):
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, message):
                    autoban.read_signatures(path)

    def test_rules_record_is_normalized_and_absent_forces_a_reload(self):
        path = self.root / 'blocked-rules.txt'
        self.assertIsNone(autoban.read_rules(path))
        path.write_text('# applied\n192.0.2.7\n2001:db8::1/128\n2001:db8:1:2::5/64\n')
        self.assertEqual(autoban.read_rules(path),
                         {'192.0.2.7', '2001:db8::1', '2001:db8:1:2::/64'})
        path.write_text('not-an-address\n')
        with self.assertRaisesRegex(ValueError, 'line 1'):
            autoban.read_rules(path)

    def test_write_lines_replaces_atomically_with_private_mode(self):
        path = self.root / 'state' / 'blocked-ips.txt'
        autoban.write_lines(path, ['192.0.2.7', '2001:db8::1'])
        self.assertEqual(path.read_text(), '192.0.2.7\n2001:db8::1\n')
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(path.parent.glob('*.tmp')), [])
        self.assertEqual(autoban.read_addresses(path), {'192.0.2.7', '2001:db8::1'})


class TestMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='autoban main test ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'blocked-ips.txt'
        self.rules = self.root / 'blocked-rules.txt'
        self.fake = FakeTransmission(torrents=[{
            'id': 1, 'name': 'debian.iso', 'peers': [
                {'address': '192.0.2.7', 'client_name': 'aria2/1.37.0'},
                {'address': '2001:db8::9', 'client_name': 'Transmission 4.1.4',
                 'peer_id': peer_id('-PC0200-')},
                {'address': '198.51.100.1', 'client_name': 'qBittorrent 5.0'},
                {'address': 'not-an-ip', 'client_name': 'aria2/1.37.0'},
            ]}])

    def _main(self, *args):
        stdout = io.StringIO()
        argv = ['--state-file', str(self.state),
                '--signatures-file', str(self.root / 'signatures.txt'), *args]
        with mock.patch.object(autoban, 'RPC', return_value=self.fake), \
                contextlib.redirect_stdout(stdout):
            autoban.main(argv)
        return stdout.getvalue()

    def test_dry_run_reports_matches_without_changing_anything(self):
        output = self._main('--dry-run')
        self.assertIn('NEW 192.0.2.7', output)
        self.assertIn('NEW 2001:db8::9', output)
        self.assertNotIn('198.51.100.1', output)
        self.assertIn('DRY RUN', output)
        self.assertNotIn('session_set', self.fake.methods())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.rules.exists())

    def test_short_client_prefix_option_is_a_usage_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            self._main('--client-prefix', 'ar')
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('at least 4 characters', stderr.getvalue())
        self.assertEqual(self.fake.calls, [])

    def _hold_lock(self):
        lock_path = self.root / 'lock'
        holder = lock_path.open('w')
        self.addCleanup(holder.close)
        holder.write('4242\n')
        holder.flush()
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_path

    def test_overlapping_run_is_refused_before_contacting_transmission(self):
        lock_path = self._hold_lock()
        with self.assertRaisesRegex(RuntimeError, 'refusing to overlap'):
            self._main()
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.state.exists())
        # The refused run must not erase the holder's diagnostic PID.
        self.assertEqual(lock_path.read_text(), '4242\n')

    def test_dry_run_does_not_need_the_lock(self):
        self._hold_lock()
        self.assertIn('DRY RUN', self._main('--dry-run'))

    def test_applying_run_records_its_pid_and_releases_the_lock(self):
        self._main()
        lock_path = self.root / 'lock'
        self.assertEqual(lock_path.read_text(), f'{os.getpid()}\n')
        with lock_path.open('a') as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_apply_then_rerun_without_changes_skips_the_reload(self):
        output = self._main()
        self.assertIn('Applied Transmission blocklist (2 parsed ranges)', output)
        self.assertEqual(self.state.read_text(), '192.0.2.7\n2001:db8::9\n')
        self.assertEqual(self.rules.read_text(), '192.0.2.7\n2001:db8::9\n')
        self.assertEqual(self.fake.served.splitlines(), [
            'peer-ban:192.0.2.7-192.0.2.7', 'peer-ban:2001:db8::9-2001:db8::9'])
        self.assertEqual(self.fake.blocklist_url, DEFAULT_URL)

        self.fake.calls.clear()
        output = self._main()
        self.assertIn('No rule changes; nothing to reload', output)
        self.assertNotIn('blocklist_update', self.fake.methods())


if __name__ == '__main__':
    unittest.main()
