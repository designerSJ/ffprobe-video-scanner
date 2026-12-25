#!/bin/sh
# macOS opens .command files in Terminal when they are double-clicked.
exec sh "$(dirname -- "$0")/video-scanner.sh"
