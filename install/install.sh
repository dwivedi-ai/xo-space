#!/bin/sh
# Installs XO Space for the person who runs it:
#
#   curl -fsSL <address of this file> | sh
#   curl -fsSL <address of this file> | sh -s -- --version 2.4.0 --no-open
#
# It downloads one file, checks it, unpacks it in ~/.local/share/xo-space and hands over to `xo-space setup`.
# It never uses sudo. Everything is in functions and starts on the last line, so half a script does nothing.

say() { printf '%s\n' "$*" >&2; }

fail() {
  say "XO Space was not installed: $*"
  exit 1
}

usage() {
  cat <<'TEXT'
Installs XO Space.

  --version X       this version instead of the newest
  --projects DIR    the folder your projects are in
  --no-service      don't start XO Space when you log in
  --no-start        install only
  --no-open         don't open the browser
  --yes             ask nothing

XO_SPACE_HOME      where it goes, instead of ~/.local/share/xo-space
XO_SPACE_RELEASES  another address, or a local folder, to install from
TEXT
}

clean_up() {
  if [ -n "$new" ]; then
    rm -rf "$new"
  fi
}

# Sets $platform, or says why this machine can't run XO Space.
find_platform() {
  system=$(uname -s)
  cpu=$(uname -m)
  case $cpu in
    x86_64 | amd64) cpu=x86_64 ;;
    aarch64 | arm64) cpu=arm64 ;;
    *) fail "it needs a 64-bit Intel, AMD or ARM processor, and this one is $cpu." ;;
  esac
  case $system in
    Linux)
      check_linux
      platform=linux-$cpu
      ;;
    Darwin)
      # A terminal that runs under Rosetta says x86_64 on an ARM Mac.
      if [ "$cpu" = x86_64 ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ]; then
        cpu=arm64
      fi
      macos=$(sw_vers -productVersion 2>/dev/null) || macos=
      case $macos in
        10.*) fail "it needs macOS 11 or newer, and this is macOS $macos." ;;
      esac
      platform=macos-$cpu
      ;;
    MINGW* | MSYS* | CYGWIN* | Windows*)
      fail "on Windows it runs inside WSL. Install WSL (wsl --install), open its terminal and run this again there."
      ;;
    *) fail "it runs on Linux and macOS, and this is $system." ;;
  esac
}

check_linux() {
  if [ "$(getconf LONG_BIT 2>/dev/null)" = 32 ]; then
    fail "it needs a 64-bit system, and this one is 32-bit."
  fi
  if libc=$(getconf GNU_LIBC_VERSION 2>/dev/null); then
    libc=${libc##* }
    major=${libc%%.*}
    minor=${libc#*.}
    minor=${minor%%.*}
    if [ "$major" -eq 2 ] && [ "$minor" -lt 28 ]; then
      fail "this Linux is too old: it needs glibc 2.28 or newer (Debian 10, Ubuntu 20.04, RHEL 8), and this is $libc."
    fi
  elif ldd --version 2>&1 | grep -qi musl || [ -e /etc/alpine-release ]; then
    fail "it doesn't run on Alpine and other musl systems. Use a glibc system such as Debian, Ubuntu or Fedora."
  fi
}

# Sets $base and $from: a folder, https, or http on this same machine.
find_base() {
  base=${XO_SPACE_RELEASES:-https://github.com/quirq-ai/xo-space/releases}
  base=${base%/}
  case $base in
    file://*)
      base=${base#file://}
      from=folder
      ;;
    /*) from=folder ;;
    https://*) from=https ;;
    *@*) fail "XO_SPACE_RELEASES can't have a user name in it." ;;
    http://localhost | http://localhost[:/]* | http://127.0.0.1 | http://127.0.0.1[:/]*) from=http ;;
    *) fail "XO_SPACE_RELEASES must be an https address or a folder, and it is $base." ;;
  esac
  if [ "$from" != folder ] && ! command -v curl >/dev/null 2>&1; then
    fail "it needs curl. Install curl and run this again."
  fi
}

# fetch NAME: puts that file of the release in $new.
fetch() {
  if [ "$from" = folder ]; then
    cp "$release/$1" "$new/$1" || fail "$release/$1 could not be copied."
    return
  fi
  if [ -t 2 ] && [ "$1" != SHA256SUMS ]; then
    progress=--progress-bar
  else
    progress=--silent
  fi
  curl --fail --location --show-error "$progress" --proto "=$from" --retry 3 --connect-timeout 20 \
    --speed-limit 1 --speed-time 60 --output "$new/$1" "$release/$1" ||
    fail "$release/$1 could not be downloaded. Check your connection and that this version exists."
}

check_sum() {
  # The name must match exactly; the line can have a * before it.
  wanted_sum=$(awk -v name="$1" '$2 == name || $2 == "*" name { print $1 }' "$new/SHA256SUMS")
  case $wanted_sum in
    '' | *[!0-9a-f]*) fail "the release has no checksum for $1, so it can't be trusted." ;;
  esac
  if command -v sha256sum >/dev/null 2>&1; then
    sum=$(sha256sum <"$new/$1")
  elif command -v shasum >/dev/null 2>&1; then
    sum=$(shasum -a 256 <"$new/$1")
  else
    fail "it needs sha256sum or shasum to check the download."
  fi
  if [ "${sum%% *}" != "$wanted_sum" ]; then
    fail "$1 doesn't match its checksum: the download was cut off or changed. Run this again."
  fi
}

check_space() {
  # The number before the "45%" column, because names in the other columns can have spaces in them.
  free=$(df -Pk "$home" 2>/dev/null |
    awk 'NR > 1 { for (i = 2; i <= NF; i++) if ($i ~ /^[0-9]+%$/) { print $(i - 1); exit } }')
  case $free in
    '' | *[!0-9]*) return ;;
  esac
  if [ "$free" -lt 716800 ]; then
    fail "it needs 700 MB of free disk space in $home, and there are $((free / 1024)) MB. Free some space and run this again."
  fi
}

main() {
  set -eu
  umask 022
  new=
  version=${XO_SPACE_VERSION_WANTED:-}

  # Go through the options once. What `xo-space setup` should get goes back at the end of the list.
  left=$#
  while [ "$left" -gt 0 ]; do
    option=$1
    shift
    left=$((left - 1))
    case $option in
      --version | --projects)
        [ "$left" -gt 0 ] || fail "$option needs a value."
        value=$1
        shift
        left=$((left - 1))
        if [ "$option" = --version ]; then
          version=$value
        else
          set -- "$@" --projects "$value"
        fi
        ;;
      --version=*) version=${option#*=} ;;
      --projects=*) set -- "$@" --projects "${option#*=}" ;;
      --no-service | --no-start | --no-open | --yes) set -- "$@" "$option" ;;
      -h | --help)
        usage
        exit 0
        ;;
      *) fail "$option is not an option. --help lists them." ;;
    esac
  done
  version=${version#v}
  case $version in
    *[!0-9A-Za-z.+-]*) fail "$version is not a version." ;;
  esac

  [ -n "${HOME:-}" ] || fail "HOME is not set, so there is no home folder to install into."
  home=${XO_SPACE_HOME:-$HOME/.local/share/xo-space}
  case $home in
    /*) ;;
    *) fail "XO_SPACE_HOME must be a full path, and it is $home." ;;
  esac
  find_platform
  find_base
  if [ -n "$version" ]; then
    release=$base/download/v$version
  else
    release=$base/latest/download
  fi

  mkdir -p "$home" || fail "$home could not be made."
  check_space
  trap clean_up EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  new=$(mktemp -d "$home/.new.XXXXXX") || fail "$home can't be written to."

  file=xo-space-$platform.tar.gz
  say "Downloading XO Space ${version:-(newest version)} for $platform"
  fetch SHA256SUMS
  fetch "$file"
  check_sum "$file"
  say "Unpacking"
  tar -xzof "$new/$file" -C "$new" || fail "$file could not be unpacked."
  rm -f "$new/$file" "$new/SHA256SUMS"
  [ -x "$new/xo-space/bin/xo-space" ] || fail "$file has no xo-space command in it."
  chmod -R go-w "$new/xo-space"

  # With `curl | sh` the input is this script, so questions are asked on the terminal, if there is one.
  status=0
  if [ -t 0 ]; then
    "$new/xo-space/bin/xo-space" setup --from "$new/xo-space" "$@" || status=$?
  elif (: </dev/tty) 2>/dev/null; then
    "$new/xo-space/bin/xo-space" setup --from "$new/xo-space" "$@" </dev/tty || status=$?
  else
    "$new/xo-space/bin/xo-space" setup --from "$new/xo-space" "$@" </dev/null || status=$?
  fi
  exit "$status"
}

main "$@"
