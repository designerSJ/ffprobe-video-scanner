#!/bin/sh
# Finds Python 3.10 or newer and starts the app. Used on macOS and Linux.

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1

# Apps opened by double-click may not get the PATH that a terminal has.
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
export PATH

for python in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
        exec "$python" "$here/launch.py" "$@"
    fi
done

if [ "$(uname)" = Darwin ]; then
    message="Python 3.10 or newer is needed. Get it from https://www.python.org/downloads/"
else
    message="Python 3.10 or newer is needed. On CachyOS or Arch, run: sudo pacman -S python"
fi
echo "$message"
if [ -t 0 ]; then
    printf 'Press Enter to close.'
    read -r _
elif command -v notify-send >/dev/null 2>&1; then
    notify-send "Video Scanner" "$message"
fi
exit 1
