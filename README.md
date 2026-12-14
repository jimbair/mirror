# Mirror scripts

[![ShellCheck](https://github.com/jimbair/mirror/actions/workflows/shellcheck.yml/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/shellcheck.yml) [![Tests](https://github.com/jimbair/mirror/actions/workflows/test.yml/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/test.yml) [![macOS](https://github.com/jimbair/mirror/actions/workflows/macos.yml/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/macos.yml) [![Dependabot Updates](https://github.com/jimbair/mirror/actions/workflows/dependabot/dependabot-updates/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/dependabot/dependabot-updates)

Scripts used to maintain the Linux torrent mirror at
[mirror.tsue.net](https://mirror.tsue.net/). The production host runs AlmaLinux
10 and Transmission. Deployment is manual: pushing this repository does not
update the production scripts.

## Requirements

- Python 3.11 or newer on a Unix system. Python code uses only the standard
  library; there is no package installation or build step.
- `rsync` for the Debian checker and the default full checker run. Other
  individual checkers do not require it.
- `transmission-remote` with JSON output support at
  `/usr/local/bin/transmission-remote` and access to the local daemon for
  torrent checks. The production host runs Transmission 4.1.4. The cron user
  must be able to run `transmission-remote --json --list` successfully.
- The index builder needs Bash, standard Unix utilities, and the configured
  host's Transmission, vnStat, IPv6 statistics, and speedtest data.

On macOS, the system `python3` may be too old. Install a modern Python with
`brew install python@3.11` and use `python3.11`, or
`/opt/homebrew/bin/python3.11` if Homebrew is outside your PATH. On Linux,
`python3` is suitable when its version is at least 3.11.

## Checking torrents

Run these commands from the repository root on the configured mirror host:

```sh
python3.11 new-torrents.py --help
python3.11 new-torrents.py                 # all checkers
python3.11 new-torrents.py arch            # one checker
python3.11 new-torrents.py mint --verbose  # one checker with progress
```

Available selectors are `alma`, `arch`, `cachy`, `debian`, `fedora`, `mint`,
`proxmox`, and `ubuntu`. Selectors are case-insensitive; full class names such
as `MintChecker` also work. Progress goes to stderr and is enabled automatically
when stderr is a terminal. Alerts go to stdout.

The checker compares upstream listings with a live Transmission inventory
and files under `/var/lib/transmission/Downloads`. It runs
`/usr/local/bin/transmission-remote --json --list` once per invocation, with a
30-second timeout, and shares an immutable set of complete torrent names
among all distro checkers. Stopped, downloading, and error-marked torrents
still count as known. No status page, HTML footer, or inventory cache is read.

Both the legacy RPC and JSON-RPC 2.0 response envelopes are validated, including
RPC errors returned with a successful CLI exit code. A failed query or invalid
inventory prints `ERROR:transmission: ...` and exits 1 before running distro
checks; it never substitutes an empty inventory. A valid empty torrent list
is accepted. The checker reports work to do; downloading, adding, and removing
torrents remain manual.

| Exit code | Meaning |
| --- | --- |
| `0` | Clean run (including fetch failures below the alert threshold), or successful self-update. |
| `1` | Alerts, operational/update errors, or an overlapping run holding the lock. |
| `2` | Invalid command-line arguments. |

Alerts repeat each run until their condition clears. Version-level alerts
group related files so a release change does not produce one alert per ISO.

| Alert | Meaning |
| --- | --- |
| `NEW:<target>` | A release or artifact needs mirroring. |
| `ORPHAN:<target>` | Present on disk but unknown to Transmission. |
| `STALE:<target>` | A local artifact has been superseded or removed upstream. |
| `EOL:<line>` | Local files belong to a release past its support policy. |
| `DROPPED:<line>` | A locally mirrored release has disappeared upstream. |
| `MISSING:<glob>` | No local artifacts matched the distro's expected glob. |
| `MALFORMED:<source>` | Upstream metadata is unusable or incomplete. |
| `DOWN:<domain>` | Fetch failures reached three consecutive attempts for that source; details follow. |
| `DOWN:Ubuntu-EOL (ubuntu.com)` | The support-schedule fetch failed or was served from an expired upstream cache, and the cached schedule is missing or at least 72 hours old. Fires on the first such failure. |
| `UNSAFE:<name>` | An upstream name resolves outside the download directory. |
| `EXCEPTION:<checker>` | A checker encountered an unexpected exception. |
| `ERROR:...` | A local prerequisite or state operation failed. |
| A bare hostname | A fetched response was empty or unexpectedly short. |

Failure histories are independent per source, including each Mint release
directory. Malformed metadata alerts immediately; usable portions can still
be checked. Incomplete release metadata is not evidence of removal.

Ubuntu uses the newest listed revision of each artifact within each release
line. Its default EOL policy retains a line through the final Canonical support
tier, including paid legacy support. Mint tracks all releases on its supported
versions page. Both checkers retain validated support metadata for upstream
outages; Ubuntu stores dates and recalculates EOL as the clock advances.
When Ubuntu prunes expired schedule rows, cached dates preserve their EOL
history while fresh dates continue to update. Losing or shortening an
unexpired tier, or receiving an incomplete table, alerts and retains the
previous cache. Genuine upstream support reductions also require review
instead of silently making an active release eligible for cleanup.
A schedule response that ubuntu.com's cache marks `X-Cache-Status: STALE` or
`UPDATING` counts as a failed fetch, not a changed page. Failed schedule
fetches use the cache silently while it is under 72 hours old.

## Updating the checker

Update the installed `new-torrents.py` from this repository's latest `main`
branch:

```sh
python3.11 new-torrents.py --update
# Equivalent: python3.11 new-torrents.py -u
```

Use the update option on its own. It requires network access and write access
to the script's directory. The download is limited to 2 MiB, must carry a
`Content-Length` that matches the bytes received (so a cut-short download is
refused), and is checked for valid Python and expected checker
classes/functions without executing it.
It replaces the script atomically, preserving permissions and any symlink
used to launch it. An identical download reports that it is already up to date.

Updates overwrite local edits to `new-torrents.py`. Only this script is updated;
the command exits and the next invocation uses the new version. Updating runs
independently of torrent checks and needs no Transmission CLI/daemon, rsync,
downloads, or runtime-state directory. Update errors leave the installed
script intact and exit 1; combining the option with a checker name or
`--verbose` is a usage error (exit 2).

## State and scheduling

The production checker runs hourly. The host's cron wrapper handles monitoring
using the exit code. Monitoring credentials and complete cron entries do not
belong in this repository.

Runtime state lives under `~/.config/new-torrents/`:

- `lock`: a kernel `flock` prevents overlapping runs.
- `failures.json`: consecutive source failure counts.
- `ubuntu-eol.json`: validated Ubuntu support-end dates.
- `mint-supported.json`: validated Mint support membership and the archive
  versions known when it was captured. Cached absence cannot make a later
  release EOL.

The checker's state snapshots are published through temporary files followed
by same-directory atomic replacement. State-write failures are reported while
completed checker alerts remain available.

Checker HTTP fetches allow 8 MiB of encoded data and 16 MiB after decompression.
A 30-second elapsed budget is checked between reads alongside a 10-second
socket timeout. One blocking operation can outlast the remaining budget; this
is not a process-level deadline for operating-system DNS or connection setup.
Debian's rsync listing has a separate 60-second timeout.

`mirror-index.sh` generates `.theme/header.html` and
`.theme/footer.html` under the download directory for the host's nginx
autoindex wrapper. The `.theme` directory and nginx integration must already
exist, and the cron user needs write access to that directory. Both fragments
are built before publication; each is replaced atomically with mode `0644`.
A collection or build failure leaves both previous fragments in place,
including Transmission output that lacks its `ID … Name` header or `Sum:`
total line. A failure of the second rename can leave a new header with the previous footer;
the command still exits non-zero, and each fragment remains complete.

The footer publishes the complete speedtest log, vnStat output, IPv6
statistics, and the torrent listing sorted by ratio. Dynamic text is
HTML-escaped. The index builder and torrent checker query Transmission
independently. Existing host cron jobs and installed scripts are changed
manually.

`ipv6-stats.py` supplies the index's IPv6 traffic share. It selects the first
up, non-reject IPv4 default route, or accepts `--interface NAME`. It reads IPv6
octets before total interface bytes and rejects inconsistent counters with
exit 1. Verbose mode (`--verbose`) labels the remaining bytes as `non-IPv6`,
including link-layer overhead and non-IP traffic. The displayed boot timestamp
assumes the interface counters have remained intact since boot; collection
is stateless.

`new-speedtest.sh` previews a fresh speedtest and replaces
`/home/jim/log/speedtest.log` only after you accept it. Each session stages
its own candidate beside the log, checks formatting and preview reads, and
publishes with an atomic rename and mode `0644`. The log directory must be
writable. Declining preserves the previous result; failures, EOF, and
interruption also preserve it and clean up that session's temporary file.

`transmission-upgrade.sh` verifies the release checksum, stops on source
preparation failures, and requires the installed client version to match the
requested release before reporting success. It stops before downloading if
GitHub's release metadata lacks a plain version tag or a `sha256:` digest
for the source tarball. It never downgrades: an installed version newer than
the latest release is left alone. Downloads are staged as `.part` files and
renamed when complete. When the service was running, the script restarts it
and confirms the running process is the newly installed
`/usr/local/bin/transmission-daemon`. A failed install attempts to restore a
previously running service and still exits non-zero; installed files are not
rolled back.

`transmission_aria2_autoban.py` blocks peers whose self-reported client name
or peer ID matches configured signatures (aria2, `-GT0003-`, and `-PC0200-` by
default), escalating IPv6 offenders to their /64. It serves the blocklist from
a temporary loopback listener and restores Transmission's previous blocklist
URL afterwards, including on SIGTERM or SIGHUP. If an earlier run was killed
before restoring, the next reload recognizes its own leftover URL and repairs
it. Applying runs take a lock beside the state files, so an overlapping run
exits with an error instead. Client-name prefixes need at least 4 characters.
See `--help` for options and state files.

## Tests and development

Tests create temporary files and mock network access. They do not require
Transmission, rsync, or production data:

```sh
python3.11 -B tests/test_new_torrents.py -v
python3.11 -B tests/test_mirror_index.py -v
python3.11 -B tests/test_ipv6_stats.py -v
python3.11 -B tests/test_transmission_upgrade.py -v
python3.11 -B tests/test_new_speedtest.py -v
python3.11 -B tests/test_debian_torrents_fetch.py -v
python3.11 -B tests/test_transmission_aria2_autoban.py -v
bash -n mirror-index.sh
bash -n transmission-upgrade.sh
bash -n new-speedtest.sh
bash -n debian-torrents-fetch.sh
git ls-files -z '*.sh' | xargs -0 shellcheck
```

CI runs the suites on Ubuntu and AlmaLinux 10, and ShellCheck 0.12.0 on the
shell scripts; any ShellCheck finding fails CI. Upgrade tests use disposable
sources and stub host commands to exercise preparation failures, installed
version checks, and service recovery without root or a real installation.
Speedtest tests stub the CLI and exercise concurrent approvals, cancellation,
interruptions, and publication failures using temporary logs.
Torrent-fetch tests stub rsync and keep all downloads in temporary directories;
a separate macOS workflow also runs them, with its `/bin/bash` 3.2 and BSD
tools, whenever the script or its tests change.
Upgrade release-metadata tests need `jq`, which the script itself requires.
Peer-blocking tests use a fake Transmission RPC and a loopback listener.
Representative upstream snippets and their source URLs live in
[tests/fixtures](tests/fixtures/README.md).
See [AGENTS.md](AGENTS.md) for architecture invariants and contribution guidance.

## Commit conventions

Sign off every commit with `git commit -s`.

AI-assisted commits must include the active client's native AI-attribution
trailer, including commits created through shell commands. Verify the final
message with `git log -1 --format=%B`; do not assume attribution was added
automatically.

Follow the active client's native AI-attribution defaults unchanged. Do not
override its trailer format or identity, add a second credit trailer, or
add model names or reasoning-effort labels unless the client includes them
by default.
