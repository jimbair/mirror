# AGENTS.md

Guidance for AI coding agents (and humans) working in this repository.

## What this repo is

Scripts that operate the Linux torrent mirror at [mirror.tsue.net](https://mirror.tsue.net/).
The production host runs AlmaLinux 10 with Transmission; these scripts live in
cron there. The repo has no build step or third-party Python packages. The
checker needs `transmission-remote` with JSON output support (production uses
4.1.x); Debian additionally needs rsync. The index builder needs the host
tools and data described in README.md. The checker uses Unix-only
`fcntl.flock`.

## Commands

All commands run from the repo root (the directory containing this file):

```sh
python3 tests/test_new_torrents.py -v  # tests for new-torrents.py
python3 tests/test_mirror_index.py -v  # HTML fragments and publication tests
python3 tests/test_ipv6_stats.py -v  # IPv6 counters and route selection tests
python3 tests/test_transmission_upgrade.py -v  # preparation, version, service tests
python3 tests/test_new_speedtest.py -v  # isolated interactive publication tests
python3 tests/test_debian_torrents_fetch.py -v  # isolated torrent collection tests
python3 tests/test_transmission_aria2_autoban.py -v  # fake-RPC peer blocking tests
python3 new-torrents.py --help  # checker CLI; select with a positional name
python3 new-torrents.py mint  # just Mint; names are case-insensitive
python3 new-torrents.py --update  # manual in-place self-update; -u also works
bash -n mirror-index.sh  # index wrapper syntax check
bash -n new-speedtest.sh  # interactive helper syntax check
git ls-files -z '*.sh' | xargs -0 shellcheck  # the ShellCheck workflow's check
```

- **macOS interpreters:** the system `python3` (Xcode Command Line
  Tools, 3.9.x) is too old for this repo — it fails at import time on
  the `Path | None` annotations (the scripts use 3.11+ syntax; CI pins
  3.11). The suggested solution is a locally installed modern Python from
  Homebrew: `brew install python@3.11`, then run the commands above with
  the versioned interpreter (`python3.11 tests/test_new_torrents.py -v`).
  Don't rely on a bare `python3` on macOS — the maintainer's shell does
  not have `/opt/homebrew/bin` in PATH, so it still resolves to the
  system 3.9; use the full path `/opt/homebrew/bin/python3.11` if the
  versioned name isn't in PATH. Any Python 3.11+ works.

- Tests are plain `unittest`, no external dependencies, no package install.
  The scripts under test are imported via `importlib` in each test file (the
  hyphen in `new-torrents.py` rules out a plain import) — preserve that pattern
  if you add or rename test files.
- CI (`.github/workflows/test.yml`) runs the suites on Ubuntu (Python 3.11)
  and in an `almalinux:10` container on every push to `main`, on pull
  requests, and when started by hand (`workflow_dispatch`).
  `.github/workflows/shellcheck.yml` runs ShellCheck 0.12.0 on the shell
  scripts on the same events. Any finding fails it, style notes included:
  fix the code, or disable that one check with a comment saying why.
  `.github/workflows/macos.yml` runs the torrent-fetch tests on macOS too,
  but only for pushes and pull requests that change
  `debian-torrents-fetch.sh`, its tests or that workflow, and by hand.
  GitHub's macOS runners are sometimes too scarce to pick up a job, and a
  job no runner picks up fails its whole run, so it stays out of Tests. A
  macOS run annotated "The job was not acquired by Runner" ran no tests:
  re-run it rather than looking for a bug.
- `new-torrents.py` does real network fetches and reads
  `/var/lib/transmission/Downloads` when run without mocked inputs; don't run
  the full checkers casually — tests are the safe way to exercise behavior.

## Architecture invariants

These behaviors are load-bearing; the comments in the code explain the "why".
Keep them (and their comments) intact when refactoring.

### new-torrents.py (hourly cron checker)

- **Alert contract:** each checker prints one alert per line to stdout; any
  alert makes the process exit non-zero, which is how healthchecks.io fires.
  Alerts repeat every run until the condition clears — a silent no-op (exit 0)
  is a bug, not an optimization. Never "fix" an alert into silence.
- **Transmission inventory:** run `transmission-remote --json --list` from
  `/usr/local/bin` once under the checker lock, with a 30-second timeout,
  before starting checker threads. Validate both negotiated RPC envelopes
  and every torrent name; JSON mode can exit 0 on an RPC error. A failed or
  invalid inventory must exit 1 with an operational alert, never become an
  empty snapshot that causes false NEW/ORPHAN alerts. A valid empty list is
  allowed. Share the immutable complete-name set across all checker threads;
  include stopped/downloading/error-marked torrents. Do not read status.txt or
  HTML for inventory. The same rows supply each torrent's `error` code and
  message (`error_string` in the JSON-RPC 2.0 envelope, `errorString` in the
  legacy one) for `TrackerChecker`, plus its `id`. If any of these is missing
  or invalid, the whole error state is unknown (`states` is `None`), never
  clean, and the names stay valid. IDs change when the daemon restarts, so
  never store them. Decode the reply with `surrogateescape`: a message can be
  the tracker's own bytes, which needn't be UTF-8 and must not cost the names.
- **Threading invariant:** checkers run in a `ThreadPoolExecutor`, and each
  failure-tracker counter name is owned by exactly one checker thread.
  `FailureTracker` holds a lock only so that `names()` can list one
  checker's counters while other threads add and clear theirs; iterating
  the dict unlocked raises `RuntimeError`. The lock makes single calls
  atomic, not a sequence of calls. If a new checker ever shares a
  fetch-failure name with another thread, its increment and threshold check
  must become one locked operation.
- **Failure thresholding:** a domain is only reported down after
  `FAIL_THRESHOLD` (3) consecutive failures; transient outages are swallowed by
  design. Mint directory counters are per release, so healthy siblings cannot
  reset a persistent outage. A directory that can't be read, even the newest
  one, only skips its own release's file checks: if it also hid the other
  releases' alerts, the runs before `DOWN:` would look like a recovery. The
  Ubuntu support schedule is the one exception (`_DEFERRED_FAILURE_NAMES`): its
  failures are still counted, but `DOWN:Ubuntu-EOL` is keyed on cache age
  instead. It stays silent while the cached schedule is under 72 hours old, and
  fires on the first failure when the cache is missing, older, or dated in the
  future. A response that ubuntu.com's cache marks `X-Cache-Status: STALE` or
  `UPDATING` (first word of any entry) is a failed fetch for that source
  (`_STALE_IS_FAILURE_NAMES`), never a parsed page. Ubuntu and Mint fall back
  to validated support caches (`ubuntu-eol.json` and `mint-supported.json`),
  preventing transient outages or partial parses from replacing reliable
  metadata.
- **Tracker refusals:** `TrackerChecker` starts from Transmission's per-torrent
  error in the shared snapshot. Transmission sets error 2 when a tracker
  answers an announce with a failure reason or a non-200 status, and sets it
  only for torrents with a single tracker. A refusal alerts
  `TRACKER:<name>: <reason> (N consecutive runs)` once it has lasted
  `FAIL_THRESHOLD` runs, counted as `Tracker:<name>` in `failures.json`.
  Getting no answer, HTTP 5xx, 429 and 408 answers, and local errors (code 3)
  don't count. One or two such runs in a row leave the streak and its alert as
  they are, or a tracker that misses some answers would look like a recovery
  each time; `FAIL_THRESHOLD` in a row, counted as `Silent-tracker:<name>`, end
  both, because the tracker is down by then and an outage isn't reported. That
  is a deliberate exception to the alert contract. A successful announce resets
  the streak, even with a tracker warning (code 1), and a removed torrent's
  counters are dropped. Showing no error doesn't reset it, because Transmission
  also clears the error whenever it starts a torrent, such as after a restart.
  Look up the latest announce of a torrent that has a streak but no error, and
  unless that succeeded, treat it like one that shows a refusal. An unknown
  error state alerts `MALFORMED:Transmission-errors` and leaves every counter
  alone. The reason is the tracker's own text: keep it on one bounded line,
  escaped with `_printable()`. `TRACKER_EXCLUSIONS` is the only other one:
  exact names of torrents whose refusal is already reported upstream, grouped
  under the ticket's link and skipped by `TrackerChecker` only. Delete a group
  once its ticket is fixed. Tests must patch the list and never rely on its
  shipped entries, so that deleting them changes nothing else.
- **Ask first, then judge:** only a successful announce clears Transmission's
  error, so a later try that times out or can't connect leaves an earlier
  refusal showing, for hours if the tracker stays down. Never count the
  snapshot's error by itself. Each run has Transmission announce every torrent
  showing a refusal again, with one `--reannounce`, waits for the answers and
  judges those. Doing it the other way round isn't enough: each run would
  count the answer from just after the run before, and could alert up to an
  hour after the tracker recovered. Leave out excluded torrents, and ones
  whose tracker said it was overloaded.
- **Waiting for a tracker's answer:** `--json --torrent ID --info-trackers`
  describes the latest finished announce. Ask about one torrent per call,
  because the reply has no name or ID. Go by `last_announce_time`, and not by
  `announce_state`, which stays "queued" after an "unregistered torrent"
  refusal. Transmission silently skips a torrent that is paused or was
  announced in the past two minutes, so accept an answer that recent and
  always bound the wait. It cuts the reason off at 127 bytes, possibly inside
  a character, so decode that reply leniently. An unrecognized result counts
  as a refusal: new wording must not silence the check. If a call fails, alert
  `ERROR:transmission: ...` and leave every counter alone.
- **Down trackers are not reported:** alert on what a tracker says about a
  torrent, never on a tracker that says nothing. A refusal can be repaired or
  reported upstream. An outage is only for the tracker's operator to fix, can
  last for days, and would keep the healthcheck red, which hides new alerts.
  A `DOWN:<host:port>` alert for it was added on 2026-12-22 and removed the
  next day for those reasons, so don't add one again. By hand,
  `transmission-remote --torrent all --info-trackers` shows how each torrent's
  latest announce went.
- **Malformed is not removed:** valid Fedora entries are still checked when
  siblings are malformed, but incomplete lists cannot justify STALE/DROPPED
  cleanup alerts for their affected version. A version name that is neither a
  release (`45`) nor a pre-release (`45_Beta`) is malformed too, because it
  could be any release under a new name. Both support parsers require complete
  table structure before replacing their caches. Mint's also requires all
  releases in one table, since reading just the first of two would make the
  rest EOL. Ubuntu's page must also have no support end that is implausibly
  long after the release (20 years for LTS, 3 for interims): once cached, a
  typo stays, because correcting it looks like shortened support. Ubuntu
  retains cached dates for pruned expired tiers and accepts extensions or
  corrections to expired dates. Losing or shortening an unexpired tier alerts
  and preserves the old cache. The alert names the releases and both dates, and
  says to delete the cache file if the page is right, because nothing else
  accepts the change. The maximum end date combines all four tables: a
  surviving expired ESM row must not hide lost active legacy coverage. Cached
  Mint absence can classify only archive versions known at cache time as EOL.
- **State-write errors:** report them without discarding completed alerts or
  the freshly parsed support verdict. Close the display even if persistence
  fails. The display itself is expendable: once it can't write to stderr, it
  gives up without ending the run or changing the exit code. State loaders
  treat invalid JSON and non-UTF-8 files as corrupt.
- **HTTP bounds:** encoded responses are limited to 8 MiB and decompressed
  bodies to 16 MiB. A 30-second read budget is checked between bounded reads,
  alongside a 10-second socket timeout; it is not an OS-level DNS watchdog.
  Keep gzip and both wrapped/raw deflate support, and use failure thresholding
  for response-limit errors just as for other failed fetches.
- **Locking:** `fcntl.flock` on `~/.config/new-torrents/lock` prevents
  overlapping runs; a held lock must exit non-zero and loudly (a silent skip
  would mask a stuck run from healthchecks). Open without truncating and
  rewrite the diagnostic PID only after acquiring the lock, so a refused
  invocation preserves the holder's PID.
- **Time limit:** a run that takes longer than `RUN_LIMIT` (30 minutes) is
  stopped, with exit 1 and a traceback of every thread on stdout, so that a
  stuck one can't hold the lock against all later runs. The requests' own
  limits don't cover response headers that arrive bit by bit, or a hostile page
  that keeps a parsing pattern busy for hours. Keep using `faulthandler` for
  this: its timer is a thread in C, while a busy regular expression never lets
  Python run a timer or a signal handler. The alerts found so far are lost.
- **Self-update:** `--update` / `-u` is a standalone manual command, dispatched
  before the checker lock, prerequisites, or runtime state are touched. It asks
  GitHub's API for the latest commit on `main` and downloads only that commit's
  `new-torrents.py`, because the branch's URL can serve the previous version
  for five minutes after a push. It limits the download to 2 MiB, requires a
  `Content-Length` matching the received bytes (a short read does not raise,
  and a truncated script can still parse), validates Python without executing
  it, and atomically replaces the resolved script path while preserving its
  permissions and launcher symlink. Validation expects `Checker`, `main`,
  `_parse_args`, and `_run`; keep it in sync with entry-point refactors.
  Updates never run as part of normal checks.

### Checker classes

Each `Checker` subclass documents in its docstring exactly what it watches
(that text feeds `--help`). When adding a distro, follow the existing shape:
fetch → parse → `check_iso`/`check_dir` comparisons against the live inventory
and disk → emit `NEW:`/`ORPHAN:`/`STALE:`/`EOL:`/`DROPPED:`/`MISSING:` alerts.

### ipv6-stats.py (interface traffic share)

- Select an up, non-reject IPv4 route with both destination and mask zero.
  A zero destination alone can select a more-specific route on another link.
- Read IPv6 octets before total interface bytes. Reject negative counters
  or an IPv6 subtotal greater than the total; preserve the index builder's
  last good page through a non-zero collector exit instead of clamping.
- The non-IPv6 remainder includes link-layer overhead and non-IP traffic;
  do not label it as IPv4. The boot timestamp assumes intact counter lifetimes.
  Keep collection stateless. Tests use synthetic `/proc` files, including
  counter changes between reads, and run on Ubuntu and AlmaLinux in CI.

### transmission_aria2_autoban.py (peer blocking)

- A reload temporarily points Transmission's `blocklist_url` at the script's
  own loopback listener (`http://<advertise-host>:<port>/blocklist`) and
  restores the previous URL in a `finally`. SIGTERM and SIGHUP are turned
  into `SystemExit` so that restore runs on a cron timeout or dropped session.
- A saved URL of exactly that shape is a leftover from an interrupted run:
  replace it and restore to an empty URL, without `--allow-existing-url`.
  Any other non-default URL is a custom list and must still be refused
  without the override, so keep the leftover match narrow.
- Applying runs hold an `fcntl.flock` on `lock` beside the state file and
  refuse loudly (exit 1) when it is held. Without it, two runs would mistake
  each other's live temporary URL for a leftover. Dry runs skip the lock.
  As in the checker, open without truncating and write the PID only after
  acquiring the lock.
- Client-name prefixes need at least 4 characters (peer-ID prefixes 4-20
  bytes). Matches are saved permanently to `blocked-ips.txt`, so an overly
  short prefix would ban legitimate peers for good.
- The temporary listener chooses an IPv6 socket for an IPv6
  `--bind-address`; `HTTPServer` alone always creates an IPv4 socket.
- Tests in `tests/test_transmission_aria2_autoban.py` use a fake RPC that
  downloads the real payload from the loopback listener, and call `main()`
  with an explicit `argv` list.

## Adding a new distro checker

The feature-addition recipe for `new-torrents.py`:

1. Subclass `Checker` and implement `check()`. The class **must** have a
   docstring whose first line states what it watches: the `--help` checker
   list is generated from those first lines, and a missing docstring has
   crashed `--help` before.
2. Append the class to the `CHECKERS` list. That list is the single source
   of truth — CLI selection (short name and class name), the `--help`
   epilogue, and the default full-suite run all derive from it. Nothing
   else to wire up.
3. Do all network I/O through `self.fetch(url, name)` + `self.body_ok(...)`,
   and all disk/status comparisons through `self.check_iso()` /
   `self.check_dir()`. Those already implement the path-traversal guard
   (`_safe_path`) and exact whole-name inventory matching — don't reimplement
   either.
4. Give the checker its own fetch-failure counter name(s); no two checker
   threads may share a name (threading invariant above).
5. If the upstream page doesn't match the expected shape, alert
   `MALFORMED:<source>` — never silently skip. An unhandled exception is
   caught by `Checker.run()` and reported as `EXCEPTION:<Checker>`, which
   keeps the failure isolated, but a clean MALFORMED is the established
   response to structure drift (see Fedora's `torrents.json` handling for
   the careful pattern: check valid entries, alert on unusable metadata, and
   avoid removal conclusions for malformed versions).
6. Test with the shared helpers at the top of `tests/test_new_torrents.py`:
   `make_checker(cls, iso_dir, known_torrents, ...)` to construct, and
   `fake_fetch_fn` / `fake_fetch_seq` to inject pages (both pad past
   `body_ok()`'s 250-char minimum), `patch('subprocess.run')` for
   rsync-based checkers, and an injected `now` clock for date logic.
   Call `main()` with an explicit `argv` list, never relying on `sys.argv`.
7. If you add a *new* test file (rather than extending an existing one),
   give it a job in `.github/workflows/test.yml`; the existing test files
   are already covered.

Exit-code contract to preserve in any change: 0 = clean or self-update success,
1 = alerts, operational/update errors, lock held, or stopped at the time limit,
2 = usage error. `--help` and `--update` exit without creating the checker
lockfile.

## Bug-scan primer

Recurring bug classes in this codebase (all from real regressions) and where
they live:

- **Fragile upstream parsing.** Every checker scrapes HTML, JSON, or an rsync
  listing with no schema guarantee. Check parse assumptions against the live
  page, not just the fixtures; unexpected shape must become a `MALFORMED:`
  alert.
- **Transfer/encoding quirks** in `Checker.fetch()`: raw-deflate mislabeled
  as `deflate`, garbage charsets, truncated gzip (`EOFError`), mid-response
  drops (`http.client.HTTPException`), unusable charsets and redirects
  (`ValueError`). Each has a `test_fetch_*` case.
- **Name matching** must stay whole-name (`_known_torrents` set
  membership); a substring check would hide a missing release (`-42` vs
  `-420`). Preserve spaces and HTML characters from JSON without stripping,
  whitespace splitting, or HTML entity conversion.
- **Scraped names are untrusted input**: `_safe_path()` blocks `..`/absolute
  traversal (alerting `UNSAFE:`) and judges only the name, because symlinks in
  the download directory are the maintainer's; `stat()` must tolerate dangling
  and looping ones; zero-byte ISOs count as missing. `Checker.alert()` escapes
  every alert with `_printable()`, so upstream text can't forge a line.
- **Numeric vs lexical ordering**: versions and release dates are compared
  as numbers/tuples, never strings (a CachyOS regression was exactly this).
- **Date-dependent logic**: EOL verdicts re-derive from cached dates as the
  clock advances (`_eol_from()` is a pure function of data + `now`). New date
  logic must take an injectable clock or its tests will rot.
- **Alert fan-out**: one upstream release change spans many files — group
  alerts (Mint's version-bump logic) instead of firing one per file.
- **State durability**: every persisted file (`failures.json`,
  `ubuntu-eol.json`, `mint-supported.json`, `speedtest.log`, and the HTML
  header/footer) is published through a temporary file and same-directory
  replacement (`os.replace` in Python, `mv` in the shell scripts). Never copy
  over the public destination: that exposes a truncated snapshot to concurrent
  readers.

## Conventions

- **Python:** standard library only, Python 3.11+ syntax (CI pins 3.11 on
  Ubuntu and distro python3 on AlmaLinux). No third-party imports.
- **Comments:** the codebase documents invariants, edge cases, and historical
  bugs in long inline comments (e.g. the flock-vs-PID-file rationale, the
  sort-key fallback behavior). Write new comments at the same depth: explain
  *why*, especially where behavior looks surprising or has a production
  incident behind it. Do not strip them during refactors.
- **Tests:** add or extend tests for behavior changes in the matching
  `tests/test_*.py`. Tests construct their own fixtures (sample tables, temp
  dirs) and mock the network — follow that style; clean up tempdirs.
- **Commits:** conventional-commit style with a scope, lowercase subject
  (`fix(ubuntu): ...`, `test(fetch): ...`, `chore: ...`, `docs: ...`).
- **Sign-off and attribution:** sign off every commit with `git commit -s`.
  AI-assisted commits must include the active client's native AI-attribution
  trailer, including commits created through shell commands. Verify the final
  message with `git log -1 --format=%B`; do not assume attribution was added
  automatically.
  Follow the active client's native AI-attribution defaults unchanged. Do not
  override its trailer format or identity, add a second credit trailer, or
  add model names or reasoning-effort labels unless the client includes them
  by default.
- **Branches:** prefix new branches `bionic/` (e.g. `bionic/fix-...`), per
  existing PR history.

## Shell scripts

- `debian-torrents-fetch.sh` — rsyncs all current Debian `.torrent` files;
  run manually when a new Debian release drops. It runs on the maintainer's
  macOS laptop (in `~/Downloads`, cleared by hand once the torrents are
  added), so keep it compatible with macOS `/bin/bash` 3.2, BSD utilities,
  and openrsync, as well as Linux. Failed setup, rsync, or moves must exit
  non-zero and preserve any downloaded files for recovery; collecting no
  torrents at all also fails (exit 4) and keeps the tree. Tests
  in `tests/test_debian_torrents_fetch.py` use disposable working directories
  and a stubbed rsync; CI runs them on Ubuntu, AlmaLinux and macOS, so they
  check `/bin/bash` 3.2 and the BSD utilities, but not openrsync.
- `new-speedtest.sh` — interactive; re-runs the speedtest and swaps
  `/home/jim/log/speedtest.log` only if you accept its displayed candidate.
  Stage each session uniquely beside the log, check writes and previews,
  then publish atomically with mode `0644`. Cancellation, failure, and
  interruption clean up only that session's candidate. Tests in
  `tests/test_new_speedtest.py` cover overlapping previews and publication
  failures with disposable paths and a stub CLI; CI runs them on both OSes.
- `mirror-index.sh` — generates nginx autoindex header/footer fragments in
  `Downloads/.theme/` using Transmission, vnStat, IPv6 statistics, and the
  speedtest log. Build both before publishing, HTML-escape dynamic text, and
  replace each atomically with mode `0644`. Publish only a listing that
  starts with the `ID … Name` header and ends with the `Sum:` total, since
  `transmission-remote` can exit 0 without printing its table. It and the
  checker query Transmission independently. Tests in `tests/test_mirror_index.py` stub
  collectors and use disposable directories; CI runs them on Ubuntu and AlmaLinux.
- `transmission-upgrade.sh` — builds Transmission from source on AlmaLinux
  (root, dnf) while upstream package bugs are open. Destructive by design
  (replaces the system daemon); verify version and checksums before running
  it on a host. Abort failed directory setup, stale cleanup, extraction, or
  directory changes before building. Verify the installed client version
  matches the requested release before reporting success. Release metadata
  must yield a plain version tag and exactly one `sha256:` asset digest;
  `jq -r` prints `null` for missing fields, so keep the `// empty` guards.
  Compare versions with `sort -V` and never downgrade a newer local build.
  Download to `<tarball>.part` and rename only after curl succeeds. When the
  service was restarted, confirm with `-ef` that its `/proc/<MainPID>/exe` is
  the installed daemon; do not run `transmission-daemon --version` as root,
  because it loads settings from root's config directory before exiting.
  These paths and service recovery are covered by
  `tests/test_transmission_upgrade.py` with host commands stubbed in CI.
  A failed install or interruption attempts to restore a previously running
  service and still exits non-zero; this does not roll back installed files.

## Context that lives outside this repo

- **Deployment is manual**: changes in this repo do not reach the production
  host automatically — the maintainer copies them over by hand or explicitly
  runs `new-torrents.py --update` for that script. A merged change is not live
  until it has been deployed.
- **Cadence (informational only)**: `new-torrents.py` runs hourly on the
  production host. The actual cron entries live on the host and are
  intentionally not in this repo.
- **The healthchecks.io URL is secret — never write it into this repo.**
  The ping is done by the cron wrapper, not the scripts; publishing the URL
  (or its /fail endpoint) would let anyone poison the alerts or mask a real
  outage. Do not add the URL, a ping endpoint, or full cron lines to code,
  comments, tests, or documentation, and treat any pasted in by a user the
  same way: flag it rather than commit it.
- **Host state**: ISOs, `~/.config/new-torrents/`, and vnstat/speedtest data
  exist only on the production host, never in this checkout.

## Production paths referenced in code

- ISOs/downloads: `/var/lib/transmission/Downloads` (`ISO_DIR`)
- Index fragments: `.../Downloads/.theme/header.html` and `footer.html`
- Speedtest log: `/home/jim/log/speedtest.log`
- Runtime state: `~/.config/new-torrents/` (failures.json, lock,
  ubuntu-eol.json, mint-supported.json)

When editing constants, remember these are hardcoded for the production host
and the tests rely on the same values.
