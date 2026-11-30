#!/usr/bin/env bash
# MyPortal software deployment (Linux and macOS): install, upgrade or uninstall
# one package with apt, dnf/yum or Homebrew. MyPortal validates the values
# before queueing; they are checked again here and only passed as arguments.
set -u
action="${MYPORTAL_SOFTWARE_ACTION:-}"
apt_package="${MYPORTAL_SOFTWARE_APT:-}"
dnf_package="${MYPORTAL_SOFTWARE_DNF:-}"
brew_package="${MYPORTAL_SOFTWARE_BREW:-}"
brew_cask="${MYPORTAL_SOFTWARE_BREW_CASK:-0}"

valid() {
  [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9.+_@/-]{0,127}$ ]]
}

case "$action" in
  install|upgrade|uninstall) ;;
  *) echo "Unknown action '$action'."; exit 2 ;;
esac

if [ "$(uname -s)" = "Darwin" ]; then
  if [ -z "$brew_package" ]; then echo "No Homebrew package is set for this application."; exit 3; fi
  if ! valid "$brew_package"; then echo "The Homebrew package name is not valid."; exit 2; fi
  brew=""
  for candidate in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    if [ -x "$candidate" ]; then brew="$candidate"; break; fi
  done
  if [ -z "$brew" ]; then echo "Homebrew is not installed on this Mac."; exit 3; fi
  owner="$(stat -f %Su "$brew")"
  # Homebrew refuses to run as root: run it as the user who owns it.
  run_brew() {
    if [ "$(id -u)" -eq 0 ] && [ "$owner" != "root" ]; then
      sudo -H -u "$owner" env HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 NONINTERACTIVE=1 "$brew" "$@"
    else
      HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 NONINTERACTIVE=1 "$brew" "$@"
    fi
  }
  kind="--formula"
  if [ "$brew_cask" = "1" ]; then kind="--cask"; fi
  case "$action" in
    install) run_brew install "$kind" "$brew_package" ;;
    upgrade)
      if run_brew list "$kind" "$brew_package" >/dev/null 2>&1; then
        run_brew upgrade "$kind" "$brew_package"
      else
        run_brew install "$kind" "$brew_package"
      fi ;;
    uninstall)
      if run_brew list "$kind" "$brew_package" >/dev/null 2>&1; then
        run_brew uninstall "$kind" "$brew_package"
      else
        echo "The package is not installed."
      fi ;;
  esac
  exit $?
fi

if command -v apt-get >/dev/null 2>&1; then
  if [ -z "$apt_package" ]; then echo "No apt package is set for this application."; exit 3; fi
  if ! valid "$apt_package"; then echo "The apt package name is not valid."; exit 2; fi
  export DEBIAN_FRONTEND=noninteractive
  case "$action" in
    install) apt-get update -q && apt-get install -y -q -- "$apt_package" ;;
    upgrade) apt-get update -q && apt-get install -y -q --only-upgrade -- "$apt_package" ;;
    uninstall) apt-get remove -y -q -- "$apt_package" ;;
  esac
  exit $?
fi

manager=""
for candidate in dnf yum; do
  if command -v "$candidate" >/dev/null 2>&1; then manager="$candidate"; break; fi
done
if [ -n "$manager" ]; then
  if [ -z "$dnf_package" ]; then echo "No dnf package is set for this application."; exit 3; fi
  if ! valid "$dnf_package"; then echo "The dnf package name is not valid."; exit 2; fi
  case "$action" in
    install) "$manager" install -y -- "$dnf_package" ;;
    upgrade) "$manager" upgrade -y -- "$dnf_package" ;;
    uninstall) "$manager" remove -y -- "$dnf_package" ;;
  esac
  exit $?
fi

echo "No supported package manager (apt, dnf or yum) was found on this device."
exit 3
