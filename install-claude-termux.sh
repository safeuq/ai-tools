#!/data/data/com.termux/files/usr/bin/bash
# Install, refresh or repair Claude Code on Termux (aarch64).
# Wraps ferrumclaudepilgrim/claude-code-android and covers what it leaves out:
# pinned installer, disk check, single run, npm migration, repair, zsh PATH.
#
#   curl -fsSL https://raw.githubusercontent.com/safeuq/ai-tools/main/install-claude-termux.sh | bash
#
# Options go after "bash -s --"; see --help.
set -uo pipefail

# To move the pin: read the new scripts, then update all three values.
REPO=ferrumclaudepilgrim/claude-code-android
COMMIT=61ee25ec96ee4bf2ce8fcfb566734fb019f8a995   # v3.1.0, 2026-12-20
SHA_install=e274ba31cea7722f0a23be1c6322cfbba41cb2bce8b00cb98ee76724fbea8a8d
SHA_migrate=894fd5573c406779d45e7bd56cb932b7f825a520f33b53f4785371f9e9c14d46

say(){ printf '[setup] %s\n' "$1"; }
die(){ printf '[setup] ERROR: %s\n' "$1" >&2; exit 1; }

usage(){
  cat <<'HELP'
Install, refresh or repair Claude Code on Termux.

  (no option)  install, refresh or repair, whichever is needed
  --check      report only, change nothing
  --latest     use upstream's newest installer instead of the pinned one
HELP
}

# Everything runs from main, so bash has read the whole script before it
# starts. That makes "curl ... | bash" safe if the download is cut short.
main(){
CHECK=0 LATEST=0
for a in "$@"; do case "$a" in
  --check) CHECK=1 ;;
  --latest) LATEST=1 ;;
  -h|--help) usage; exit 0 ;;
  *) die "unknown option: $a" ;;
esac; done

[ -n "${PREFIX:-}" ] && [ -d "${HOME:-/nonexistent}" ] || die "run this inside Termux"
[ "$(uname -m)" = aarch64 ] || die "needs 64-bit ARM; this is $(uname -m)"
case "${TERMUX_VERSION:-}" in googleplay.*) die "Google Play Termux is not supported; use F-Droid or GitHub Termux" ;; esac

VERSIONS="$HOME/.local/share/claude/versions"
BIN="$PREFIX/bin/claude"
NPM="$PREFIX/lib/node_modules/@anthropic-ai/claude-code"

has_versions(){ compgen -G "$VERSIONS/*.*.*" >/dev/null; }
healthy(){ [ -x "$BIN" ] && CC_SKIP_UPDATE_CHECK=1 "$BIN" --version 2>/dev/null </dev/null | grep -q '(Claude Code)'; }
claude_running(){
  [ -n "${CLAUDECODE:-}" ] && return 0
  grep -lsF "$VERSIONS/" /proc/[0-9]*/maps 2>/dev/null | grep -q . && return 0
  pgrep -f "$NPM/" >/dev/null 2>&1
}
free_mb(){ df -Pk "$HOME" | awk 'NR==2{print int($4/1024)}'; }

# Same order as upstream's own detection.
if has_versions && [ -f "$BIN" ] && [ ! -L "$BIN" ]; then MODE=refresh
elif [ -d "$NPM" ] || { [ -L "$BIN" ] && readlink "$BIN" | grep -q 'node_modules/@anthropic-ai/claude-code'; }; then MODE=migrate
else MODE=install; fi

# Estimates: a release is ~350 MB; a full install adds glibc and upgrades.
if [ "$MODE" = refresh ]; then NEED=800; else NEED=1500; fi
NEED="${MIN_FREE_MB:-$NEED}"
FREE="$(free_mb)"

if [ "$CHECK" = 1 ]; then
  say "mode: $MODE"
  say "free space: $FREE MB (needs $NEED MB)"
  if claude_running; then say "claude is running: close it before installing"; else say "claude is not running"; fi
  exit 0
fi

if claude_running; then die "Claude is running. Close every session, then run this from a plain Termux shell"; fi

require_space(){ # MB
  local f; f="$(free_mb)"
  [ "$f" -ge "$1" ] || die "only $f MB free, need about $1 MB (override with MIN_FREE_MB=n)"
}
require_space "$NEED"

mkdir -p "$PREFIX/tmp"
if command -v flock >/dev/null; then
  exec 9>"$PREFIX/tmp/install-claude.lock"
  flock -n 9 || die "another install is already running"
else
  exec 9>/dev/null
  say "flock not found; make sure no other install is running"
fi

# The upstream questions need the terminal even if this script was piped in.
if [ ! -t 0 ] && { : </dev/tty; } 2>/dev/null; then exec </dev/tty; fi

command -v curl >/dev/null || pkg install -y curl || die "could not install curl"
TMP="$(mktemp -d "$PREFIX/tmp/install-claude.XXXXXX")" || die "could not create a temporary folder"
trap 'rm -rf "$TMP"' EXIT

fetch(){ # install|migrate
  local ref=$COMMIT want="SHA_$1" got ans=''
  [ "$LATEST" = 0 ] || ref=main
  curl -fsSL --connect-timeout 30 "https://raw.githubusercontent.com/$REPO/$ref/$1.sh" -o "$TMP/$1.sh" || die "could not download $1.sh"
  got="$(sha256sum "$TMP/$1.sh" | cut -d' ' -f1)"
  if [ "$got" != "${!want}" ]; then
    [ "$LATEST" = 1 ] || die "$1.sh does not match its pinned checksum; not running it"
    say "$1.sh differs from the reviewed version. Read it at: $TMP/$1.sh"
    read -r -p "[setup] Run it anyway? [y/N] " ans || true
    [ "$ans" = y ] || die "stopped; nothing was changed"
  fi
  bash -n "$TMP/$1.sh" || die "$1.sh is incomplete"
}
run(){ bash "$TMP/$1.sh" 9>&-; }

say "mode: $MODE"
if [ "$MODE" = migrate ]; then SCRIPT=migrate; else SCRIPT=install; fi
fetch "$SCRIPT"
rc=0; run "$SCRIPT" || rc=$?
[ "$rc" != 130 ] || exit 130

# Repair: upstream's refresh never downloads a new binary, so when nothing
# starts, set the saved versions aside to make it do a full install.
if [ "$MODE" = refresh ] && ! healthy; then
  say "the saved Claude versions do not start; doing a full reinstall"
  say "chats, login and settings are kept"
  require_space "${MIN_FREE_MB:-1500}"
  ASIDE="$VERSIONS.broken.$(date +%s)"
  mv "$VERSIONS" "$ASIDE" || die "could not set the old versions aside"
  rc=0; run install || rc=$?
  if healthy; then
    rm -rf "$ASIDE"
  else
    if has_versions; then
      say "old versions kept at $ASIDE"
    else
      rm -rf "$VERSIONS"; mv "$ASIDE" "$VERSIONS"
      say "old versions put back"
    fi
    die "repair failed (exit $rc); see the messages above"
  fi
fi

healthy || die "Claude does not start (installer exit $rc); see the messages above"

# Upstream only edits .bashrc.
if [ -f "$HOME/.zshrc" ] && ! grep -Eq '^[^#]*\.local/bin' "$HOME/.zshrc"; then
  printf '\n# Claude Code launcher\nexport PATH="$PATH:$HOME/.local/bin"\n' >> "$HOME/.zshrc"
  say "added ~/.local/bin to PATH in ~/.zshrc"
fi

[ "$rc" = 0 ] || say "Claude works, but the installer reported a problem (exit $rc); see above"
say "ready: $(CC_SKIP_UPDATE_CHECK=1 "$BIN" --version 2>/dev/null </dev/null | grep '(Claude Code)' | head -1)"
exit "$rc"
}

main "$@"; exit
