#!/bin/bash
# Build and upgrade Transmission from source on alma10
# until BZ#2401885 / BZ#2401887 are resolved.
#
# Must be run as root

# Configuration
SRC_DIR="/usr/src/transmission"
GITHUB_API="https://api.github.com/repos/transmission/transmission/releases/latest"
SERVICE="transmission-daemon"
TRANSMISSION_REMOTE="/usr/local/bin/transmission-remote"
TRANSMISSION_DAEMON="/usr/local/bin/transmission-daemon"
PROC_ROOT="/proc"

# Helpers
log()  { echo "[$(date '+%H:%M:%S')] $*"; }
die()  { echo "[ERROR] $*" >&2; exit 1; }

installed_version() {
    local output
    output=$("$TRANSMISSION_REMOTE" --version 2>&1) || return 1
    grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' <<< "$output" | head -1
}

# True when $1 is strictly newer than $2. sort -V compares each numeric
# component, so 4.10.0 is newer than 4.9.0; a plain string test would treat
# any difference as an upgrade and downgrade a newer local build.
version_newer() {
    [[ "$1" != "$2" ]] \
        && [[ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" == "$1" ]]
}

# jq -r prints the string "null" for a missing field, and "null" passes a
# non-empty check. "// empty" makes absent metadata produce no output, so
# these helpers fail instead of handing a placeholder to later steps.
release_version() {
    local version
    version=$(jq -r '.tag_name // empty' <<< "$1") || return 1
    # The tag names the build directory prepare_build removes and must compare
    # equal to installed_version's output, so accept only that version shape.
    [[ "$version" =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] || return 1
    printf '%s\n' "$version"
}

release_digest() {
    local digest
    # GitHub reports asset digests as "<algorithm>:<hex>". A missing digest
    # used to reach the comparison as "null" and fail as a checksum mismatch
    # that deleted the tarball and asked for a re-run, which could never pass.
    # Require exactly one sha256 digest for the named asset.
    digest=$(jq -r --arg name "$2" \
        '[.assets[]? | select(.name == $name) | .digest // empty]
         | if length == 1 then .[0] else empty end' <<< "$1") || return 1
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "${digest#sha256:}"
}

fetch_tarball() {
    # Download beside the final name and rename only after curl succeeds. A
    # cut-off transfer written straight to $TARBALL_PATH was later reused as
    # "already present", failed its checksum, and needed another run. The
    # speed limit aborts a stalled transfer instead of waiting indefinitely.
    local partial="$TARBALL_PATH.part"
    log "Downloading $TARBALL..."
    if ! curl -fL --progress-bar --connect-timeout 15 \
            --speed-limit 1024 --speed-time 60 \
            -o "$partial" "$RELEASE_BASE/$TARBALL"; then
        rm -f -- "$partial"
        die "Tarball download failed: $RELEASE_BASE/$TARBALL"
    fi
    mv -f -- "$partial" "$TARBALL_PATH" || die "Could not move download into place: $TARBALL_PATH"
}

prepare_build() {
    if [[ -d "$BUILD_DIR" ]]; then
        log "Source directory already exists; removing stale build: $BUILD_DIR"
        rm -rf -- "$BUILD_DIR" || die "Could not remove stale build: $BUILD_DIR"
    fi
    log "Extracting $TARBALL..."
    # tar can create the expected directory before failing partway through.
    # Its exit status, not directory existence alone, establishes that the
    # source is complete. A failed cd must also stop before cmake can build
    # an unrelated project in the caller's working directory.
    tar xf "$TARBALL_PATH" -C "$SRC_DIR" || die "Tarball extraction failed"
    [[ -d "$BUILD_DIR" ]] || die "Expected source dir not found after extraction: $BUILD_DIR"
    cd -- "$BUILD_DIR" || die "Could not enter source directory: $BUILD_DIR"
}

verify_running_daemon() {
    local pid
    pid=$(systemctl show --property=MainPID --value "$SERVICE") \
        || die "Could not query the main process of $SERVICE"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || die "$SERVICE has no running main process (MainPID=$pid)"
    # Compare files rather than asking the daemon for its version: running
    # transmission-daemon --version as root loads settings from root's config
    # directory before it exits. /proc/<pid>/exe resolves to the file the
    # process was started from, even after that path is replaced, so -ef (same
    # device and inode) proves the service runs the binary this install wrote.
    [[ "$PROC_ROOT/$pid/exe" -ef "$TRANSMISSION_DAEMON" ]] \
        || die "$SERVICE (PID $pid) is not running the installed $TRANSMISSION_DAEMON; check the unit's ExecStart"
    log "$SERVICE (PID $pid) is running the installed $TRANSMISSION_DAEMON."
}

verify_install() {
    local installed_now
    installed_now=$(installed_version) || die "Failed to query installed version after install"
    [[ -n "$installed_now" ]] || die "Failed to capture installed version after install"
    # A successful install command can still leave the old executable in
    # place. Check the requested release before reporting upgrade success.
    [[ "$installed_now" == "$LATEST_VERSION" ]] \
        || die "Installed version $installed_now does not match expected $LATEST_VERSION"
    # The client check proves what was installed, not what the service runs.
    # A daemon that was stopped before the upgrade stays stopped, unchecked.
    if [[ "$SERVICE_RESTARTED" == true ]]; then
        verify_running_daemon
    fi
    log "Upgrade complete. Installed version: $installed_now"
}

restart_service() {
    systemctl start "$SERVICE" || return 1
    sleep 2
    systemctl is-active --quiet "$SERVICE"
}

restore_service_on_exit() {
    local result=$?
    trap - EXIT HUP INT TERM
    if [[ "$RESTART_SERVICE" == true ]]; then
        log "Restoring $SERVICE after upgrade failure..."
        # An unsuccessful install can still leave usable binaries behind.
        # Try to restore the original running state, but retain the install
        # error and make a failed recovery explicit instead of claiming
        # success. This is recovery, not a rollback of installed files.
        if ! restart_service; then
            echo "[ERROR] Could not restore $SERVICE — check: journalctl -u $SERVICE" >&2
            result=1
        fi
    fi
    exit "$result"
}

install_build() {
    RESTART_SERVICE=false
    SERVICE_RESTARTED=false
    trap restore_service_on_exit EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM

    if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
        # Arm recovery before stopping: even a failed stop or an interrupt
        # immediately after it must not strand a previously running daemon.
        RESTART_SERVICE=true
        log "Stopping $SERVICE..."
        systemctl stop "$SERVICE" || die "Could not stop $SERVICE; install aborted"
    fi

    log "Installing..."
    cmake --install build || die "Install stage failed"

    if [[ "$RESTART_SERVICE" == true ]]; then
        log "Restarting $SERVICE..."
        restart_service || die "$SERVICE failed to start — check: journalctl -u $SERVICE"
        RESTART_SERVICE=false
        SERVICE_RESTARTED=true
        log "$SERVICE restarted successfully."
    else
        log "$SERVICE was not running before the upgrade; leaving it stopped."
    fi
    trap - EXIT HUP INT TERM
}

# Expose release parsing, preparation, verification, and the install lifecycle
# to tests without running root-only setup, network requests, builds, or
# installation on source.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return
fi

# Must be run as root
[[ $EUID -eq 0 ]] || die "This script must be run as root."

# Must be run on a system with dnf (only tested on Alma10)
command -v dnf &>/dev/null || die "This script requires dnf"

# Check build / runtime dependencies
MISSING=()
for pkg in cmake gcc gcc-c++ make pkgconf-pkg-config curl jq xz libcurl-devel; do
    rpm -q "$pkg" &>/dev/null || MISSING+=("$pkg")
done
if [[ ${#MISSING[@]} -gt 0 ]]; then
    die "Missing required packages: ${MISSING[*]}
       Install with: dnf install -y ${MISSING[*]}"
fi

# Cache the API response for both version and checksum data
log "Checking GitHub for latest Transmission release..."
API_RESPONSE=$(curl -fsSL --connect-timeout 15 --max-time 60 "$GITHUB_API") \
    || die "GitHub API request failed."

# Check upstream for a new release
LATEST_VERSION=$(release_version "$API_RESPONSE") \
    || die "Could not determine latest version from GitHub API (missing or unexpected tag_name)."
log "Latest available version: $LATEST_VERSION"

# Grab the checksum
TARBALL_DIGEST=$(release_digest "$API_RESPONSE" "transmission-${LATEST_VERSION}.tar.xz") \
    || die "GitHub API has no sha256 digest for transmission-${LATEST_VERSION}.tar.xz; refusing to download unverified source."

# Check installed version
INSTALLED_VERSION=""
if [[ -x "$TRANSMISSION_REMOTE" ]]; then
    INSTALLED_VERSION=$(installed_version) || die "Could not query installed Transmission version"
fi

# Exit if we can't find the installed version
[[ -n "$INSTALLED_VERSION" ]] || die "Transmission does not appear to be installed yet."
log "Currently installed version: $INSTALLED_VERSION"

# If upstream matches our current version, nothing to do
if [[ "$INSTALLED_VERSION" == "$LATEST_VERSION" ]]; then
    log "Already up to date ($INSTALLED_VERSION). Nothing to do."
    exit 0
fi
if version_newer "$INSTALLED_VERSION" "$LATEST_VERSION"; then
    log "Installed $INSTALLED_VERSION is newer than the latest release $LATEST_VERSION; not downgrading."
    exit 0
fi

# We've got one!
log "Upgrade available: $INSTALLED_VERSION -> $LATEST_VERSION"

# Check if we already have the tarball
TARBALL="transmission-${LATEST_VERSION}.tar.xz"
TARBALL_PATH="$SRC_DIR/$TARBALL"
RELEASE_BASE="https://github.com/transmission/transmission/releases/download/${LATEST_VERSION}"

mkdir -p -- "$SRC_DIR" || die "Could not create source directory: $SRC_DIR"

if [[ -f "$TARBALL_PATH" ]]; then
    log "Tarball already present: $TARBALL_PATH"
else
    fetch_tarball
fi

# Check the checksum baby
log "Verifying checksum..."
ACTUAL_DIGEST=$(sha256sum "$TARBALL_PATH" | awk '{print $1}')
if [[ "$ACTUAL_DIGEST" != "$TARBALL_DIGEST" ]]; then
    rm -f "$TARBALL_PATH"
    die "Checksum mismatch — tarball deleted. Re-run to download fresh.
       Expected: $TARBALL_DIGEST
       Got:      $ACTUAL_DIGEST"
fi
log "Checksum OK."

# Extract it, fresh if needed
BUILD_DIR="$SRC_DIR/transmission-${LATEST_VERSION}"
prepare_build

# Build it
log "Configuring build..."
cmake -B build -DCMAKE_BUILD_TYPE=Release || die "Build stage 1 failed"
log "Compiling (using $(nproc) cores)..."
cmake --build build -- -j"$(nproc)" || die "Build stage 2 failed"

install_build

verify_install
exit 0
