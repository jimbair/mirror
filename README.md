# Mirror scripts

[![ShellCheck](https://github.com/jimbair/mirror/actions/workflows/shellcheck.yml/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/shellcheck.yml) [![Tests](https://github.com/jimbair/mirror/actions/workflows/test.yml/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/test.yml) [![macOS](https://github.com/jimbair/mirror/actions/workflows/macos.yml/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/macos.yml) [![Dependabot Updates](https://github.com/jimbair/mirror/actions/workflows/dependabot/dependabot-updates/badge.svg)](https://github.com/jimbair/mirror/actions/workflows/dependabot/dependabot-updates)

Scripts that run the Linux torrent mirror at
[mirror.tsue.net](https://mirror.tsue.net/), an AlmaLinux 10 host seeding with
[Transmission](https://github.com/transmission/transmission/). The main one,
`new-torrents.py`, checks hourly for new releases to mirror and old ones to
remove; the others build the index page, look after Transmission, and collect
Debian torrents. Deployment is manual: pushing to this repository doesn't
update the host.

## Requirements

- Python 3.11 or newer on a Unix system, standard library only; there is
  nothing to install or build. On macOS the system `python3` is too old:
  `brew install python@3.11` and use `python3.11` as below
  (`/opt/homebrew/bin/python3.11` if Homebrew isn't on your `PATH`). On
  Linux, `python3` works if it is 3.11 or newer.
- For torrent checks, `/usr/local/bin/transmission-remote` with JSON output
  support (production runs Transmission 4.1.x), able to reach the local
  daemon as the cron user.
- `rsync` for the Debian checker, which a full run includes, and for
  `debian-torrents-fetch.sh`.

## Checking torrents

`new-torrents.py` compares what each distribution offers upstream with
Transmission's torrent list and the files in `/var/lib/transmission/Downloads`,
then reports what needs downloading or cleaning up. Adding, downloading and
removing torrents stays manual.

```sh
python3.11 new-torrents.py --help          # lists checkers and alert forms
python3.11 new-torrents.py                 # all checkers
python3.11 new-torrents.py mint --verbose  # one checker, with live progress
```

The checkers are `alma`, `arch`, `cachy`, `debian`, `fedora`, `mint`,
`proxmox`, `tracker` and `ubuntu`; names are case-insensitive, and class names
such as `MintChecker` work too. `tracker` checks the torrents themselves
rather than a distribution, reporting the ones their tracker keeps refusing.
Alerts go to stdout, one per line. Progress goes to stderr and is shown by
default when stderr is a terminal.

| Exit code | Meaning |
| --- | --- |
| `0` | Clean run (including fetch failures and tracker refusals below the alert threshold), or a successful self-update. |
| `1` | Alerts, an operational or update error, another run holding the lock, or a run stopped after 30 minutes. |
| `2` | Invalid command-line arguments. |

An alert repeats every run until its condition clears. Version-level alerts
cover a whole release instead of repeating for each file.

| Alert | Meaning |
| --- | --- |
| `NEW:<target>` | A release or artifact needs mirroring. |
| `ORPHAN:<target>` | On disk but unknown to Transmission. |
| `STALE:<target>` | Superseded or removed upstream. |
| `EOL:<line>` | Local files for a release past its support policy. |
| `DROPPED:<line>` | Local files for a release no longer offered upstream. |
| `MISSING:<glob>` | No local files match that distro's expected glob. |
| `MALFORMED:<source>` | Upstream metadata is unusable or incomplete. Usable parts are still checked, but incomplete data never triggers a removal alert. `MALFORMED:Transmission-errors` means Transmission's own error fields were unreadable. `MALFORMED:Ubuntu-EOL: ...` names the support dates in doubt; if it lasts and Canonical's page is right, delete `ubuntu-eol.json` as it says. |
| `DOWN:<domain>` | Three fetches in a row from that source failed; the reason and count follow. |
| `DOWN:Ubuntu-EOL (ubuntu.com)` | Ubuntu's support schedule couldn't be fetched (a stale copy from ubuntu.com's cache counts as a failure), and the cached schedule is missing, at least 72 hours old, or future-dated. Can fire on the first failure. |
| `TRACKER:<torrent>` | The torrent's tracker refused it on three runs in a row, for example as not authorized; the reason and count follow. Runs that got no answer never count, nor do temporary errors such as HTTP 503, and three of those in a row end the alert. |
| `UNSAFE:<name>` | An upstream name would lead outside the download directory. |
| `EXCEPTION:<checker>` | A checker crashed; details follow. |
| `ERROR:...` | A local prerequisite or state operation failed. If the torrent list can't be read, `ERROR:transmission: ...` ends the run before any checks. The tracker check also raises it, without ending the run, if Transmission can't announce a refused torrent again or say how that went. |
| A bare hostname | That source returned an empty or unexpectedly short page. |

Ubuntu keeps a release line until Canonical stops supporting it in any form,
including the paid legacy add-on. Mint follows its supported-versions page.
Both fall back to the last validated support data when upstream is down or
returns a partial page.

Transmission shows a tracker's refusal until an announce succeeds, even if
every later try got no answer, and it can wait two hours between tries. The
tracker check therefore has it announce those torrents again and judges only
the new answer. That usually takes a second or two, and up to 90 seconds if
the tracker doesn't respond. If the tracker accepts a torrent again, this also
gets it going without anyone stepping in.

When `TRACKER:` fires, download the `.torrent` file again from the
distribution and replace the torrent: distributions sometimes re-issue one
under the same name, and the tracker then refuses the old copy. If the new
copy is refused too, the tracker is out of step with the distribution's own
download page, so report it upstream. To silence the alert until it's fixed,
commit the torrent's name to `TRACKER_EXCLUSIONS` in `new-torrents.py`, and
delete it again afterwards. Removing the torrent instead turns the alert into
`NEW:` for as long as the distribution offers it.

A tracker that is down isn't reported, because only its operator can fix that.
If it refused a torrent before, that alert stays on for two more runs and
starts over if the tracker still refuses the torrent once it's back.
`transmission-remote --torrent all --info-trackers` shows how each torrent's
latest announce went. Torrents that list more than one tracker aren't checked.

Runtime state lives in `~/.config/new-torrents/`: `lock` keeps runs from
overlapping; `failures.json` counts consecutive fetch failures per source, and
a tracker's refusals and missed answers per torrent; `ubuntu-eol.json` and
`mint-supported.json` cache the support data.

A run that takes more than 30 minutes is stopped, so that it can't block the
ones after it. Instead of its alerts it prints `Timeout (0:30:00)!` and where
each part of it was stuck. The next run starts afresh.

In production the checker runs hourly from cron, and the cron wrapper turns
its exit code into a monitoring ping. Monitoring credentials and complete
cron entries stay out of this repository.

## Updating the checker

```sh
python3.11 new-torrents.py --update  # or -u
```

This replaces the copy of `new-torrents.py` you run with the latest version
from this repository's `main` branch; no other script is updated. The
download is checked for size and completeness and validated as Python
without running it, then swapped in atomically, keeping the file's
permissions and any symlink used to launch it. Local edits to the script are
overwritten. Use the option on its own: it needs network access and write
access to the script's directory, but not Transmission. If the update fails,
the installed script is left as it was and the command exits 1.

## Other scripts

- **`mirror-index.sh`** writes the header and footer that the host's nginx
  wraps around its autoindex listing, into
  `/var/lib/transmission/Downloads/.theme/`. The header shows the torrent
  count and total size; the footer shows the speedtest log, vnStat traffic,
  the IPv6 share and the torrent list sorted by ratio. The paths to the tools
  and logs it reads are set at the top of the script. The `.theme` directory
  and nginx configuration must already exist, and the cron user needs write
  access to the directory. If anything can't be collected or built, the
  previous page stays up.
- **`ipv6-stats.py`** prints the share of interface traffic that has been
  IPv6 since boot, for the index footer. It uses the interface of the IPv4
  default route unless given `--interface NAME`; `--verbose` adds the raw
  byte counts.
- **`new-speedtest.sh`** re-runs the speedtest when the logged result looks
  off, and replaces `/home/jim/log/speedtest.log` only if you accept the new
  result.
- **`transmission-upgrade.sh`** builds the latest Transmission release from
  source and installs it; run it as root on AlmaLinux. It verifies the
  release checksum, never downgrades, and restarts the daemon if it was
  running. A failed install tries to restore the service but doesn't roll
  back installed files.
- **`transmission_aria2_autoban.py`** blocks peers whose client name or peer
  ID matches a signature (aria2, `-GT0003-` and `-PC0200-` by default),
  widening an IPv6 block to the whole /64 once five addresses in it have
  matched. It briefly points Transmission's blocklist URL at a loopback
  listener, then restores it. `--dry-run` previews without changing
  anything; `--help` covers the options and state files.
- **`debian-torrents-fetch.sh`** rsyncs every current Debian `.torrent` file
  into `torrents/` under the current directory. Run it by hand when a Debian
  release comes out; it works on macOS as well as Linux. If anything fails,
  it keeps what it downloaded and exits non-zero.

## Development

Tests use temporary directories, stubbed commands and mocked network access,
so they don't need Transmission, root or production data. From the
repository root:

```sh
python3.11 -B -m unittest discover -s tests  # every suite
for s in *.sh; do bash -n "$s"; done         # shell syntax
git ls-files -z '*.sh' | xargs -0 shellcheck
```

To run one suite, give its file: `python3.11 -B tests/test_new_torrents.py -v`.
The upgrade script's release-metadata tests are skipped when `jq` isn't
installed.

CI runs the suites on Ubuntu and AlmaLinux 10, and ShellCheck 0.12.0, where
any finding fails the build. A separate macOS workflow runs the torrent-fetch
tests under `/bin/bash` 3.2 and BSD tools whenever that script or its tests
change. [tests/fixtures](tests/fixtures/README.md) holds the upstream page
extracts the parsers are tested against.

[AGENTS.md](AGENTS.md) covers architecture invariants, adding a distro
checker, and commit conventions. Sign off every commit with `git commit -s`.
