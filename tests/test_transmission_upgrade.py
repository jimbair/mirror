#!/usr/bin/env python3
"""Exercise upgrade preparation, verification, and service recovery safely."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parent.parent / 'transmission-upgrade.sh'


@unittest.skipUnless(shutil.which('jq'), 'jq is a runtime requirement of the upgrade script')
class TestReleaseMetadata(unittest.TestCase):
    ASSET = 'transmission-4.1.4.tar.xz'
    DIGEST = hashlib.sha256(b'disposable release').hexdigest()

    def _run(self, function, response, *args):
        if not isinstance(response, str):
            response = json.dumps(response)
        body = 'source "$1"; shift; "$@"'
        return subprocess.run(
            ['bash', '-c', body, 'upgrade-metadata-test', str(SCRIPT),
             function, response, *args],
            capture_output=True, text=True, timeout=5)

    def _release(self, digest='sha256:' + DIGEST, name=ASSET):
        asset = {'name': name}
        if digest is not ...:
            asset['digest'] = digest
        return {'tag_name': '4.1.4', 'assets': [{'name': 'other.zip'}, asset]}

    def test_release_version_accepts_a_plain_release_tag(self):
        for tag in ('4.1.4', '3.00'):
            with self.subTest(tag=tag):
                result = self._run('release_version', {'tag_name': tag})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, tag + '\n')

    def test_release_version_rejects_missing_or_unexpected_tags(self):
        # jq -r renders a missing tag as "null"; that must not pass as a
        # version, and the tag must stay safe to embed in the build path.
        for response in ({}, {'tag_name': None}, {'tag_name': ''},
                         {'tag_name': 'v4.1.4'}, {'tag_name': '4.1.4-beta.1'},
                         {'tag_name': '../4.1'}, 'not json'):
            with self.subTest(response=response):
                result = self._run('release_version', response)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')

    def test_release_digest_returns_the_sha256_hex(self):
        result = self._run('release_digest', self._release(), self.ASSET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.DIGEST + '\n')

    def test_release_digest_rejects_unusable_metadata(self):
        # Each of these previously produced a non-empty value (often "null")
        # that could only fail later as a misleading checksum mismatch.
        cases = {
            'missing digest': self._release(digest=...),
            'null digest': self._release(digest=None),
            'other algorithm': self._release(digest='sha512:' + 'a' * 128),
            'bare hex': self._release(digest=self.DIGEST),
            'short hex': self._release(digest='sha256:abc123'),
            'missing asset': self._release(name='transmission-4.1.3.tar.xz'),
            'no assets': {'tag_name': '4.1.4'},
            'duplicate assets': {'assets': [
                {'name': self.ASSET, 'digest': 'sha256:' + self.DIGEST},
                {'name': self.ASSET, 'digest': 'sha256:' + 'b' * 64}]},
            'invalid json': 'not json',
        }
        for label, response in cases.items():
            with self.subTest(label):
                result = self._run('release_digest', response, self.ASSET)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')


class TestVersionOrdering(unittest.TestCase):
    def _newer(self, first, second):
        result = subprocess.run(
            ['bash', '-c', 'source "$1"; version_newer "$2" "$3"',
             'upgrade-ordering-test', str(SCRIPT), first, second],
            capture_output=True, text=True, timeout=5)
        return result.returncode == 0

    def test_components_compare_numerically(self):
        self.assertTrue(self._newer('4.10.0', '4.9.0'))
        self.assertTrue(self._newer('4.2.0', '4.1.4'))
        self.assertTrue(self._newer('5.0', '4.1.4'))

    def test_older_or_equal_versions_are_not_newer(self):
        # An older install must still upgrade; equal versions are handled as
        # "already up to date" before this comparison.
        for first, second in (('4.9.0', '4.10.0'), ('4.1.3', '4.1.4'), ('4.1.4', '4.1.4')):
            with self.subTest(first=first, second=second):
                self.assertFalse(self._newer(first, second))


class TestTarballDownload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='transmission download test ')
        self.addCleanup(self.tmp.cleanup)
        self.tarball = Path(self.tmp.name) / 'transmission-4.1.4.tar.xz'

    def _run(self, curl_body):
        # The stub writes wherever the script's -o points, like curl would.
        body = '''source "$1"
TARBALL=transmission-4.1.4.tar.xz
TARBALL_PATH=$2
RELEASE_BASE=https://downloads.invalid/4.1.4
log() { :; }
curl() {
    local output=
    while (( $# )); do
        if [[ "$1" == -o ]]; then output=$2; shift; fi
        shift
    done
''' + curl_body + '''
}
fetch_tarball
printf 'FETCHED\\n'
'''
        return subprocess.run(
            ['bash', '-c', body, 'upgrade-download-test', str(SCRIPT), str(self.tarball)],
            capture_output=True, text=True, timeout=5)

    def test_completed_download_is_renamed_into_place(self):
        result = self._run('printf complete > "$output"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('FETCHED', result.stdout)
        self.assertEqual(self.tarball.read_text(), 'complete')
        self.assertFalse(self.tarball.with_name(self.tarball.name + '.part').exists())

    def test_interrupted_download_leaves_no_reusable_tarball(self):
        # Previously the partial file sat at the final name, was reused on
        # the next run as "already present", and failed its checksum.
        result = self._run('printf partial > "$output"; return 18')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Tarball download failed', result.stderr)
        self.assertNotIn('FETCHED', result.stdout)
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])


class TestUpgradePreparation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='transmission upgrade test ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sources = self.root / 'sources'
        self.sources.mkdir()
        self.build = self.sources / 'transmission-4.1.4'
        self.archive = self.root / 'release.tar'
        with tarfile.open(self.archive, 'w') as archive:
            payload = b'# disposable source fixture\n'
            info = tarfile.TarInfo('transmission-4.1.4/CMakeLists.txt')
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

    def _run(self, stubs=''):
        body = '''source "$1"
SRC_DIR=$2
TARBALL_PATH=$3
TARBALL=release.tar
BUILD_DIR=$4
''' + stubs + '''
prepare_build
printf 'BUILD_REACHED:%s\\n' "$PWD"
'''
        return subprocess.run(
            ['bash', '-c', body, 'upgrade-preparation-test', str(SCRIPT),
             str(self.sources), str(self.archive), str(self.build)],
            cwd=self.root, capture_output=True, text=True, timeout=5)

    def test_success_extracts_and_enters_the_expected_source_directory(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('BUILD_REACHED:' + str(self.build), result.stdout)
        self.assertEqual((self.build / 'CMakeLists.txt').read_bytes(),
                         b'# disposable source fixture\n')

    def test_success_removes_stale_source_before_extraction(self):
        self.build.mkdir()
        (self.build / 'stale.txt').write_text('old build')
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.build / 'stale.txt').exists())
        self.assertTrue((self.build / 'CMakeLists.txt').is_file())

    def test_failed_stale_cleanup_stops_before_extraction(self):
        self.build.mkdir()
        stale = self.build / 'stale.txt'
        stale.write_text('old build')
        result = self._run('''rm() { return 7; }
tar() { printf 'TAR_REACHED\\n'; }
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Could not remove stale build', result.stderr)
        self.assertNotIn('TAR_REACHED', result.stdout)
        self.assertNotIn('BUILD_REACHED', result.stdout)
        self.assertEqual(stale.read_text(), 'old build')

    def test_failed_extraction_with_partial_directory_stops_before_build(self):
        result = self._run('''tar() {
    mkdir -p "$BUILD_DIR"
    printf partial > "$BUILD_DIR/partial.txt"
    return 17
}
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Tarball extraction failed', result.stderr)
        self.assertNotIn('BUILD_REACHED', result.stdout)
        self.assertEqual((self.build / 'partial.txt').read_text(), 'partial')
        self.assertTrue(self.archive.is_file())

    def test_missing_expected_directory_stops_before_build(self):
        result = self._run('tar() { return 0; }\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Expected source dir not found', result.stderr)
        self.assertNotIn('BUILD_REACHED', result.stdout)

    def test_failed_directory_change_stops_before_build(self):
        result = self._run('cd() { return 1; }\n')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Could not enter source directory', result.stderr)
        self.assertNotIn('BUILD_REACHED', result.stdout)


class TestUpgradeVersionVerification(unittest.TestCase):
    def _run(self, output='transmission-remote 4.1.4 (build abc123)', status=0):
        body = '''source "$1"
LATEST_VERSION=4.1.4
TRANSMISSION_REMOTE=remote
version_output=$2
version_status=$3
remote() {
    [[ "$*" == --version ]] || return 99
    printf '%s\\n' "$version_output" >&2
    return "$version_status"
}
verify_install
'''
        return subprocess.run(
            ['bash', '-c', body, 'upgrade-version-test', str(SCRIPT), output, str(status)],
            capture_output=True, text=True, timeout=5)

    def test_matching_installed_version_reports_success(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Upgrade complete. Installed version: 4.1.4', result.stdout)

    def test_old_or_unexpected_installed_version_fails(self):
        for version in ('4.1.3', '4.2.0'):
            with self.subTest(version=version):
                result = self._run('transmission-remote ' + version)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('does not match expected 4.1.4', result.stderr)
                self.assertIn(version, result.stderr)
                self.assertNotIn('Upgrade complete', result.stdout)

    def test_missing_installed_version_fails(self):
        for output in ('', 'no version available'):
            with self.subTest(output=output):
                result = self._run(output)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Failed to capture installed version', result.stderr)
                self.assertNotIn('Upgrade complete', result.stdout)

    def test_failed_version_command_fails_even_if_output_matches(self):
        result = self._run(status=7)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Failed to query installed version', result.stderr)
        self.assertNotIn('Upgrade complete', result.stdout)


class TestRunningDaemonVerification(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='transmission daemon test ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.daemon = self.root / 'transmission-daemon'
        self.daemon.write_text('installed build')
        self.old_daemon = self.root / 'old-transmission-daemon'
        self.old_daemon.write_text('previous build')
        self.proc = self.root / 'proc'

    def _process(self, pid, executable):
        # /proc/<pid>/exe behaves like a symlink to the started executable.
        (self.proc / str(pid)).mkdir(parents=True)
        (self.proc / str(pid) / 'exe').symlink_to(executable)

    def _run(self, main_pid='4321', show_status=0, restarted='true'):
        body = '''source "$1"
LATEST_VERSION=4.1.4
TRANSMISSION_REMOTE=remote
TRANSMISSION_DAEMON=$2
PROC_ROOT=$3
main_pid=$4
show_status=$5
SERVICE_RESTARTED=$6
remote() { printf 'transmission-remote 4.1.4 (build abc123)\\n'; }
systemctl() {
    # Log to stderr: stdout is the MainPID value the script captures.
    printf 'SYSTEMCTL:%s\\n' "$*" >&2
    [[ "$*" == "show --property=MainPID --value transmission-daemon" ]] || return 99
    printf '%s\\n' "$main_pid"
    return "$show_status"
}
verify_install
'''
        return subprocess.run(
            ['bash', '-c', body, 'upgrade-daemon-test', str(SCRIPT), str(self.daemon),
             str(self.proc), main_pid, str(show_status), restarted],
            capture_output=True, text=True, timeout=5)

    def test_restarted_service_running_the_installed_binary_succeeds(self):
        self._process(4321, self.daemon)
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('(PID 4321) is running the installed', result.stdout)
        self.assertIn('Upgrade complete. Installed version: 4.1.4', result.stdout)

    def test_service_running_another_binary_fails(self):
        # For example, a unit whose ExecStart still names a distro binary, or
        # a process started from the file this install replaced.
        self._process(4321, self.old_daemon)
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('is not running the installed', result.stderr)
        self.assertNotIn('Upgrade complete', result.stdout)

    def test_missing_main_process_fails(self):
        for main_pid in ('0', '', 'unknown'):
            with self.subTest(main_pid=main_pid):
                result = self._run(main_pid=main_pid)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('has no running main process', result.stderr)
                self.assertNotIn('Upgrade complete', result.stdout)

    def test_failed_systemd_query_fails(self):
        self._process(4321, self.daemon)
        result = self._run(show_status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Could not query the main process', result.stderr)
        self.assertNotIn('Upgrade complete', result.stdout)

    def test_service_that_was_not_restarted_is_not_checked(self):
        result = self._run(restarted='false')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('SYSTEMCTL:', result.stderr)
        self.assertIn('Upgrade complete', result.stdout)


class TestUpgradeServiceRecovery(unittest.TestCase):
    def _run(self, *, running=True, stop_result=0, install_result=0,
             start_result=0, interrupt=False):
        # Shell functions replace every host operation used by install_build.
        # The invocation log and state model let us check ordering and the
        # final service state without installing anything or using systemd.
        body = '''source "$1"
active=$2
stop_result=$3
install_result=$4
start_result=$5
interrupt=$6
log() { printf 'LOG:%s\\n' "$*"; }
sleep() { :; }
systemctl() {
    printf 'SYSTEMCTL:%s\\n' "$*"
    case "$1" in
        is-active) [[ "$active" == true ]] ;;
        stop)
            [[ "$stop_result" == 0 ]] || return "$stop_result"
            active=false ;;
        start)
            [[ "$start_result" == 0 ]] || return "$start_result"
            active=true ;;
        *) return 99 ;;
    esac
}
cmake() {
    printf 'INSTALL:%s\\n' "$*"
    if [[ "$interrupt" == true ]]; then kill -TERM "$$"; fi
    return "$install_result"
}
install_build
printf 'FINAL_ACTIVE:%s\\n' "$active"
printf 'RESTARTED:%s\\n' "$SERVICE_RESTARTED"
'''
        return subprocess.run(
            ['bash', '-c', body, 'transmission-upgrade-test', str(SCRIPT),
             str(running).lower(), str(stop_result), str(install_result),
             str(start_result), str(interrupt).lower()],
            capture_output=True, text=True, timeout=5)

    def test_successful_upgrade_restarts_an_active_service(self):
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line for line in result.stdout.splitlines()
                 if line.startswith(('SYSTEMCTL:', 'INSTALL:'))]
        self.assertEqual(calls, [
            'SYSTEMCTL:is-active --quiet transmission-daemon',
            'SYSTEMCTL:stop transmission-daemon',
            'INSTALL:--install build',
            'SYSTEMCTL:start transmission-daemon',
            'SYSTEMCTL:is-active --quiet transmission-daemon',
        ])
        self.assertIn('FINAL_ACTIVE:true', result.stdout)
        self.assertIn('RESTARTED:true', result.stdout)

    def test_successful_upgrade_keeps_an_inactive_service_stopped(self):
        result = self._run(running=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('INSTALL:--install build', result.stdout)
        self.assertNotIn('SYSTEMCTL:stop', result.stdout)
        self.assertNotIn('SYSTEMCTL:start', result.stdout)
        self.assertIn('FINAL_ACTIVE:false', result.stdout)
        self.assertIn('RESTARTED:false', result.stdout)

    def test_failed_stop_aborts_before_installation(self):
        result = self._run(stop_result=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('INSTALL:', result.stdout)
        self.assertIn('install aborted', result.stderr)

    def test_failed_install_attempts_service_recovery_and_still_fails(self):
        result = self._run(install_result=9)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Install stage failed', result.stderr)
        self.assertIn('Restoring transmission-daemon', result.stdout)
        self.assertIn('SYSTEMCTL:start transmission-daemon', result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith(
            'SYSTEMCTL:is-active --quiet transmission-daemon'))

    def test_failed_install_does_not_start_an_originally_inactive_service(self):
        result = self._run(running=False, install_result=9)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('SYSTEMCTL:start', result.stdout)

    def test_failed_recovery_is_reported(self):
        result = self._run(install_result=9, start_result=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Install stage failed', result.stderr)
        self.assertIn('Could not restore transmission-daemon', result.stderr)

    def test_failed_restart_is_reported(self):
        result = self._run(start_result=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('transmission-daemon failed to start', result.stderr)
        self.assertIn('Could not restore transmission-daemon', result.stderr)

    def test_interrupted_install_restores_service_and_preserves_failure(self):
        result = self._run(interrupt=True)
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertIn('SYSTEMCTL:start transmission-daemon', result.stdout)
        self.assertIn('SYSTEMCTL:is-active --quiet transmission-daemon', result.stdout)


if __name__ == '__main__':
    unittest.main()
