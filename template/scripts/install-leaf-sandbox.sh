#!/usr/bin/env bash
# scripts/install-leaf-sandbox.sh (issue #950) — let Claude Code's leaf sandbox start on a host
# whose AppArmor restricts unprivileged user namespaces (Ubuntu >= 24.04:
# kernel.apparmor_restrict_unprivileged_userns = 1). There, Ubuntu's `bwrap-userns-restrict`
# profile lets /usr/bin/bwrap create ONE user namespace but runs what it starts under
# `unpriv_bwrap` (`audit deny capability`), so Claude Code's seccomp helper cannot write
# /proc/self/setgroups in the NESTED namespace it needs and every sandboxed Bash call fails.
#
# The fix is narrow and opt-in: a byte copy of /usr/bin/bwrap, alone in its own root-owned
# directory, plus an AppArmor profile that grants `userns` to that ONE path and nothing else.
# /usr/bin/bwrap and every other program keep Ubuntu's restriction. A claude leaf gets the
# directory first on its PATH only while the directory holds nothing but the copy, both are
# root-owned, not group/other-writable and not symlinks, and the copy is executable and
# identical to /usr/bin/bwrap (leaves.sandbox_bin_dir / leaves.sandbox_path). `pdca doctor`
# looks for bwrap, and probes it, on that same PATH.
#
#   sudo scripts/install-leaf-sandbox.sh              install, check as $SUDO_USER, keep or roll back
#   scripts/install-leaf-sandbox.sh --print           show every file it would install; no root, writes nothing
#   sudo scripts/install-leaf-sandbox.sh --uninstall  unload the profile, then remove every installed file
#
# Policy (as scripts/bootstrap-tools.sh): never run from `make install` or any non-interactive
# path — a host-security change is the human's decision, made with `sudo` (`make sandbox-install`).
# Every check runs before the first write. A re-run rewrites nothing that is already identical.
# The nested check runs as the invoking user ($SUDO_USER), never as root: root is not
# restricted, so a root check would prove nothing. A run that fails after its first write puts
# the host back as it found it: what the run added is removed; what it replaced is restored,
# including the owner and mode of a directory it reused and the profile the kernel had loaded.
# An install, an --uninstall and the apt refresh each hold one lock (LOCK) from before they
# read what they will change until they exit, a rollback included, so no two of them
# interleave. The lock file is root's alone (0600, in root-only /run): no other user can open
# it, so none can hold it. It is created on first use and stays until the next boot, because
# removing it while a run waits on it would let two runs hold two different locks.
set -euo pipefail

# The host paths. Everything below derives from these six.
LIB_DIR=/usr/local/lib/pdca-harness
APPARMOR_DIR=/etc/apparmor.d
APT_CONF_DIR=/etc/apt/apt.conf.d
SYSTEM_BWRAP=/usr/bin/bwrap
AA_PROFILES=/sys/kernel/security/apparmor/profiles  # the kernel's loaded profiles
LOCK=/run/pdca-harness-leaf-sandbox.lock
LOCK_WAIT=60  # seconds a run waits for another run, or the apt refresh, to let go of LOCK

BIN_DIR="$LIB_DIR/sandbox-bin"           # holds ONLY bwrap: it goes first on a leaf's PATH
COPY="$BIN_DIR/bwrap"
REFRESH="$LIB_DIR/refresh-sandbox-bwrap" # outside sandbox-bin/, so it is never on PATH
STAGE="$LIB_DIR/.bwrap.new"              # a new copy is written here, then renamed into place
PROFILE_NAME=pdca-harness-bwrap
PROFILE="$APPARMOR_DIR/$PROFILE_NAME"
APT_HOOK="$APT_CONF_DIR/99pdca-harness-sandbox-bwrap"
MANAGED=("$COPY" "$REFRESH" "$PROFILE" "$APT_HOOK")  # every file an install writes

die() { printf 'install-leaf-sandbox: %s\n' "$*" >&2; exit 1; }
say() { printf 'install-leaf-sandbox: %s\n' "$*"; }
warn() { printf 'install-leaf-sandbox: %s\n' "$*" >&2; }

profile_text() {
  cat <<EOF
# pdca-harness leaf sandbox (issue #950) — installed by scripts/install-leaf-sandbox.sh.
# Grants user namespaces to ONE bwrap copy; /usr/bin/bwrap keeps Ubuntu's restriction.
abi <abi/4.0>,
include <tunables/global>

profile $PROFILE_NAME $COPY flags=(unconfined) {
  userns,
}
EOF
}

refresh_text() {
  cat <<EOF
#!/bin/sh
# pdca-harness leaf sandbox (issue #950) — installed by scripts/install-leaf-sandbox.sh.
# Keeps the leaf sandbox's bwrap copy identical to $SYSTEM_BWRAP; apt runs it after every
# dpkg run (DPkg::Post-Invoke). It first takes the lock the installer and its --uninstall
# hold, so it never changes anything while one of them runs. An identical copy is left alone.
# A copy it cannot refresh is removed. A copy it can neither refresh nor remove loses its
# AppArmor grant: the profile is unloaded, and its file is removed so the grant does not come
# back at the next boot. In every failure case the leaves stop using the copy, because they
# use only a copy identical to $SYSTEM_BWRAP, and \`pdca doctor\` reports the leaf sandbox
# MISSING. This script then exits non-zero. The apt hook ignores that status, so a failed
# refresh never fails apt.
set -u
src=$SYSTEM_BWRAP
dst=$COPY
tmp=$STAGE
profile=$PROFILE
loaded=$AA_PROFILES
lock=$LOCK
[ -d "\${dst%/*}" ] || exit 0          # not installed: nothing to keep current
[ -e "\$lock" ] || (umask 077 && : >>"\$lock")
if [ -L "\$lock" ] || [ ! -f "\$lock" ] || ! command exec 9<"\$lock" || ! flock -w $LOCK_WAIT 9; then
  echo "pdca-harness: could not take \$lock (another install, uninstall or refresh still holds it), so \$dst was not refreshed; if bubblewrap was upgraded, re-run: sudo scripts/install-leaf-sandbox.sh" >&2
  exit 1
fi
[ -d "\${dst%/*}" ] || exit 0          # uninstalled while this waited for the lock
if [ -x "\$src" ]; then
  if [ -f "\$dst" ] && cmp -s "\$src" "\$dst"; then exit 0; fi
  if install -o root -g root -m 0755 "\$src" "\$tmp" && mv -f "\$tmp" "\$dst"; then exit 0; fi
  rm -f "\$tmp"
  if rm -f "\$dst"; then
    echo "pdca-harness: could not refresh \$dst from \$src, so removed it; re-run: sudo scripts/install-leaf-sandbox.sh" >&2
    exit 1
  fi
  why="could not refresh \$dst from \$src, nor remove it"
else                                   # bubblewrap removed: no copy without its source
  [ -e "\$dst" ] || exit 0
  rm -f "\$dst" && exit 0
  why="\$src is gone, but \$dst could not be removed"
fi
# The copy stays, stale or without its source: withdraw its grant now and for the next boot.
echo "pdca-harness: \$why; withdrawing its AppArmor grant ($PROFILE_NAME). Fix the cause, then re-run: sudo scripts/install-leaf-sandbox.sh" >&2
if [ -e "\$profile" ]; then
  apparmor_parser -R "\$profile" >/dev/null 2>&1
  rm -f "\$profile" || echo "pdca-harness: could not remove \$profile" >&2
fi
if [ -r "\$loaded" ] && grep -q "^$PROFILE_NAME (" "\$loaded"; then
  echo "pdca-harness: the $PROFILE_NAME profile is still loaded" >&2
fi
exit 1
EOF
}

apt_hook_text() {
  cat <<EOF
// pdca-harness leaf sandbox (issue #950) — installed by scripts/install-leaf-sandbox.sh.
// Refreshes the bwrap copy when bubblewrap is upgraded. The trailing || true keeps a failed
// refresh from failing apt: the refresh says why, the leaves stop using the copy, and
// pdca doctor shows it.
DPkg::Post-Invoke { "test ! -x $REFRESH || $REFRESH || true"; };
EOF
}

print_plan() {
  printf '== %s (directory, 0755 root:root) ==\n\n' "$LIB_DIR"
  printf '== %s (directory, 0755 root:root; holds only bwrap) ==\n\n' "$BIN_DIR"
  printf '== %s (0755 root:root) ==\n' "$COPY"
  printf 'a byte copy of %s, kept identical to it by %s\n\n' "$SYSTEM_BWRAP" "$REFRESH"
  printf '== %s (0644 root:root; loaded with apparmor_parser -r) ==\n' "$PROFILE"
  profile_text; printf '\n'
  printf '== %s (0755 root:root) ==\n' "$REFRESH"
  refresh_text; printf '\n'
  printf '== %s (0644 root:root) ==\n' "$APT_HOOK"
  apt_hook_text
  printf '\n== %s (0600 root:root, empty; not installed) ==\n' "$LOCK"
  printf 'the lock every install, --uninstall and refresh takes; it stays until the next boot\n'
}

# write_file DEST MODE — stdin to DEST, root-owned. An identical file keeps its bytes (only its
# owner and mode are set); a different one is replaced.
write_file() {
  local dest="$1" mode="$2" tmp
  tmp="$(mktemp)"
  cat >"$tmp"
  if [ -f "$dest" ] && cmp -s "$tmp" "$dest"; then
    rm -f "$tmp"
    chown root:root "$dest" && chmod "$mode" "$dest"
  else
    install -o root -g root -m "$mode" "$tmp" "$dest" || { rm -f "$tmp"; return 1; }
    rm -f "$tmp"
  fi
}

# copy_bwrap — put a copy of the system bwrap at $COPY: written to $STAGE, outside sandbox-bin/
# (which holds only bwrap), then renamed into place, so a leaf running the old copy right now
# cannot make it fail (ETXTBSY). An identical copy is left alone. The refresh script does the
# same after an upgrade; it is not run from here, because it takes the lock this run holds.
copy_bwrap() {
  if [ -f "$COPY" ] && cmp -s "$SYSTEM_BWRAP" "$COPY"; then return 0; fi
  install -o root -g root -m 0755 "$SYSTEM_BWRAP" "$STAGE" && mv -f "$STAGE" "$COPY"
}

# nested_check BWRAP — can BWRAP, run as the invoking user, nest a user namespace? Prints the
# probe's output. As $SUDO_USER, because root is not subject to the restriction. The lock's
# descriptor is closed for it: a process of that user must not hold, or release, root's lock.
nested_check() {
  (cd / && sudo -u "$SUDO_USER" -- "$1" --ro-bind / / --dev /dev --proc /proc \
    --unshare-user unshare --user --map-root-user true 9<&-) 2>&1
}

need_root() {
  [ "$(id -u)" = 0 ] || die "needs root — run it with sudo: sudo $0${1:+ $1}"
}

# take_lock — hold an exclusive lock on $LOCK from here until this run exits; the EXIT trap,
# and so a rollback, runs before the descriptor closes. An install, an --uninstall and the apt
# refresh each take it before they read what they will change, so none of them runs between
# another's checks and its last write. Without it, a re-run that failed could put back part of
# an install over what a concurrent --uninstall had just removed.
take_lock() {
  command -v flock >/dev/null 2>&1 || \
    die "flock not found — install the package: sudo apt install util-linux"
  # flock needs no write access: whoever can open the file can hold the lock. So the file
  # must be root's alone, in a directory only root can write.
  [ -d "${LOCK%/*}" ] && owned_safe "${LOCK%/*}" || \
    die "${LOCK%/*} is missing, not root's, or group/others can write it — no place for $LOCK"
  [ -e "$LOCK" ] || (umask 077 && : >>"$LOCK") || die "could not create the lock $LOCK"
  if [ -L "$LOCK" ] || [ ! -f "$LOCK" ] || [ ! -O "$LOCK" ] || \
      [ -n "$(find "$LOCK" -maxdepth 0 -perm /077)" ]; then
    die "$LOCK is not a regular file that only root can open — move it aside, then re-run"
  fi
  exec 9<"$LOCK" || die "could not open the lock $LOCK"
  if ! flock -n 9; then
    say "another run is changing the leaf sandbox; waiting up to ${LOCK_WAIT}s for it to finish"
    flock -w "$LOCK_WAIT" 9 || \
      die "another run still holds $LOCK — nothing was changed; re-run when it has finished"
  fi
}

# owned_safe PATH — owned by the effective uid (root: need_root ran first) and not group- or
# other-writable.
owned_safe() {
  [ -O "$1" ] && [ -z "$(find "$1" -maxdepth 0 -perm /022)" ]
}

# profile_loaded — is our profile in the kernel? No list to read means AppArmor is not
# active, so nothing is loaded.
profile_loaded() {
  [ -r "$AA_PROFILES" ] && grep -q "^$PROFILE_NAME (" "$AA_PROFILES"
}

# check_paths — validate every install path, and the kernel's profile, BEFORE the first write.
# `install -d` would otherwise adopt a directory someone else made, with whatever it holds, and
# anything besides bwrap in sandbox-bin/ would land first on every claude leaf's PATH.
check_paths() {
  local p extra
  # `install -d` would create a missing parent too, and a rollback would leave it behind.
  [ -d "${LIB_DIR%/*}" ] || die "${LIB_DIR%/*} does not exist — this script does not create it"
  for p in "$LIB_DIR" "$BIN_DIR"; do
    if [ -L "$p" ] || { [ -e "$p" ] && [ ! -d "$p" ]; }; then
      die "$p exists but is not a directory — move it aside, then re-run"
    fi
    if [ -d "$p" ] && ! owned_safe "$p"; then
      die "$p is not root's, or group/others can write it — move it aside, then re-run"
    fi
  done
  if [ -d "$BIN_DIR" ]; then
    extra="$(find "$BIN_DIR" -mindepth 1 -maxdepth 1 ! -name bwrap -printf ' %f')"
    [ -z "$extra" ] || \
      die "$BIN_DIR must hold only bwrap, but also holds:$extra — remove them, then re-run"
  fi
  for p in "${MANAGED[@]}"; do
    if [ -L "$p" ] || { [ -e "$p" ] && [ ! -f "$p" ]; }; then
      die "$p exists but is not a regular file — move it aside, then re-run"
    fi
  done
  # A failed run reloads the profile file it found, and nothing else. A loaded profile with no
  # file gives it nothing to reload, so a failure could not put the kernel back.
  if profile_loaded && [ ! -e "$PROFILE" ]; then
    die "the $PROFILE_NAME profile is loaded, but $PROFILE is gone — remove the loaded profile first: sudo $0 --uninstall"
  fi
}

# unload_profile — take our profile out of the kernel if it is there; succeed only if it is
# gone afterwards (an exit status alone is not taken for it).
unload_profile() {
  local out
  profile_loaded || return 0
  if ! command -v apparmor_parser >/dev/null 2>&1; then
    warn "the $PROFILE_NAME profile is loaded, but apparmor_parser is not found (sudo apt install apparmor)"
    return 1
  fi
  out="$(profile_text | apparmor_parser -R 2>&1)" || true
  if profile_loaded; then
    [ -z "$out" ] || printf '%s\n' "$out" >&2
    warn "apparmor_parser -R did not unload the $PROFILE_NAME profile"
    return 1
  fi
}

uninstall() {
  local f d left=""
  # The profile goes first: one that will not unload stops the uninstall with nothing
  # removed, so the install stays whole and a re-run retries.
  unload_profile || die "nothing was removed — fix the above, then re-run: sudo $0 --uninstall"
  for f in "$APT_HOOK" "$COPY" "$STAGE" "$REFRESH" "$PROFILE"; do
    rm -f "$f" || left="$left $f"
  done
  [ -z "$left" ] || die "could not remove:$left — re-run: sudo $0 --uninstall"
  for d in "$BIN_DIR" "$LIB_DIR"; do
    [ -d "$d" ] || continue
    rmdir "$d" 2>/dev/null || \
      warn "kept $d: it holds files this script did not install: $(ls -A "$d" | tr '\n' ' ')"
  done
}

# restore_dir DIR META — put DIR back as the snapshot found it. An empty META means the run
# made DIR, so it goes; otherwise META is its "uid:gid mode", and both come back.
restore_dir() {
  local d="$1" meta="$2"
  if [ -z "$meta" ]; then
    [ ! -d "$d" ] || rmdir "$d" || { warn "could not remove $d"; return 1; }
  else
    { chown "${meta% *}" "$d" && chmod "${meta#* }" "$d"; } || \
      { warn "could not restore the owner and mode of $d"; return 1; }
  fi
}

# restore — put the host back as the snapshot in $SAVE found it. Warns about, and returns
# non-zero for, anything it could not put back.
restore() {
  local f saved out ok=0 profile_back=0
  for f in "${MANAGED[@]}"; do
    saved="$SAVE/${f##*/}"
    if [ ! -e "$saved" ]; then
      rm -f "$f" || { warn "could not remove $f"; ok=1; }
    elif [ "$f" = "$COPY" ]; then
      # By rename, so a leaf running the copy right now cannot make it fail (ETXTBSY), and
      # staged outside sandbox-bin/, which holds only bwrap.
      { cp -a "$saved" "$STAGE" && mv -f "$STAGE" "$f"; } || { warn "could not restore $f"; ok=1; }
    elif cp -a "$saved" "$f"; then
      [ "$f" != "$PROFILE" ] || profile_back=1
    else
      warn "could not restore $f"; ok=1
    fi
  done
  if [ "$was_loaded" = 0 ]; then
    unload_profile || ok=1
  elif [ "$loaded_by_run" = 0 ] && profile_loaded; then
    :  # this run loaded nothing, and the kernel still has the profile it found: leave it
  elif [ "$profile_back" = 0 ]; then
    # check_paths refused a loaded profile without its file, so the snapshot holds the file
    # the kernel had loaded. Reload nothing else in its place.
    warn "the earlier $PROFILE is not back, so the profile the kernel had loaded was not reloaded"
    ok=1
  elif ! out="$(apparmor_parser -r "$PROFILE" 2>&1)"; then
    printf '%s\n' "$out" >&2
    warn "could not load the earlier $PROFILE again"
    ok=1
  fi
  rm -f "$STAGE" || ok=1
  restore_dir "$BIN_DIR" "$bin_meta" || ok=1
  restore_dir "$LIB_DIR" "$lib_meta" || ok=1
  return "$ok"
}

case "${1:-}" in
  --print)
    print_plan
    exit 0
    ;;
  --uninstall)
    need_root --uninstall
    take_lock
    uninstall
    say "removed: the $PROFILE_NAME profile is not loaded and every installed file is gone; leaves use the system PATH"
    exit 0
    ;;
  "") ;;
  *) die "unknown argument '$1' (usage: sudo $0 [--uninstall] | $0 --print)" ;;
esac

need_root
[ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] || \
  die "run it through sudo from your own account (sudo $0): the check must run as the user the leaves run as, and \$SUDO_USER is unset or root"
[ -x "$SYSTEM_BWRAP" ] || die "$SYSTEM_BWRAP not found — install the package: sudo apt install bubblewrap"
command -v unshare >/dev/null 2>&1 || die "unshare not found — install the package: sudo apt install util-linux"

if nested_check "$SYSTEM_BWRAP" >/dev/null; then
  say "not needed: $SYSTEM_BWRAP already nests a user namespace for $SUDO_USER — installed nothing"
  if [ -e "$COPY" ] || [ -e "$PROFILE" ]; then
    say "an earlier install is still in place; remove it with: sudo $0 --uninstall"
  fi
  exit 0
fi
command -v apparmor_parser >/dev/null 2>&1 || \
  die "apparmor_parser not found — install the package: sudo apt install apparmor"
take_lock
check_paths

# --- the host changes from here on ---------------------------------------------------------
# Snapshot what is there first, so a failure puts it back rather than deleting it: a failed
# re-run must not take down an install that worked.
SAVE=""
phase=snapshot
on_exit() {
  local rc=$?
  set +e
  trap - EXIT
  if [ "$phase" = writing ]; then
    [ "$rc" -ne 0 ] || rc=1
    if restore; then
      warn "failed — the host is back as this run found it"
      rm -rf "$SAVE"
    else
      warn "failed, and could not put everything back (above); what was there is saved in $SAVE"
    fi
  elif [ -n "$SAVE" ]; then
    rm -rf "$SAVE"
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT TERM HUP

SAVE="$(mktemp -d)"
lib_meta=""; [ ! -d "$LIB_DIR" ] || lib_meta="$(stat -c '%u:%g %a' "$LIB_DIR")"
bin_meta=""; [ ! -d "$BIN_DIR" ] || bin_meta="$(stat -c '%u:%g %a' "$BIN_DIR")"
was_loaded=0; ! profile_loaded || was_loaded=1
loaded_by_run=0
for f in "${MANAGED[@]}"; do
  [ ! -e "$f" ] || cp -a "$f" "$SAVE/${f##*/}"
done

phase=writing
install -d -o root -g root -m 0755 "$LIB_DIR" "$BIN_DIR"
copy_bwrap || die "could not put a copy of $SYSTEM_BWRAP at $COPY"
chown root:root "$COPY"
chmod 0755 "$COPY"
refresh_text | write_file "$REFRESH" 0755
profile_text | write_file "$PROFILE" 0644
loaded_by_run=1
if ! out="$(apparmor_parser -r "$PROFILE" 2>&1)"; then
  printf '%s\n' "$out" >&2
  die "apparmor_parser could not load $PROFILE"
fi
if [ -d "$APT_CONF_DIR" ]; then
  apt_hook_text | write_file "$APT_HOOK" 0644
else
  warn "no $APT_CONF_DIR: nothing refreshes $COPY when bubblewrap is upgraded — re-run this script after an upgrade"
fi

# What the leaf rule (leaves.sandbox_bin_dir) relies on, checked before the copy is used:
# alone in sandbox-bin/ and identical to the system bwrap.
[ "$(ls -A "$BIN_DIR")" = bwrap ] || die "$BIN_DIR must hold only bwrap"
cmp -s "$SYSTEM_BWRAP" "$COPY" || die "$COPY is not identical to $SYSTEM_BWRAP"

if ! out="$(nested_check "$COPY")"; then
  printf '%s\n' "$out" >&2
  die "$COPY still cannot nest a user namespace for $SUDO_USER"
fi
phase=done
say "installed: $COPY nests a user namespace for $SUDO_USER; run 'pdca doctor' to confirm"
