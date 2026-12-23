#!/bin/bash
# Re-capture the opencode rig fixtures (SCHEMA.md here): the containment cases and
# the parser's stream cases. $0, offline.
#
# usage: run.sh [--bin PATH_TO_OPENCODE] [--jobs N] [CASE ...]
#   default binary: ~/.opencode/bin/opencode; output: ./<its version>/
#   no CASE = every case in capture.py's table.
#
# Another build than the installed one: `make opencode-bump VERSION=<x.y.z>`
# (packaging/opencode/bump.py) installs it under a scratch npm prefix and passes
# --bin.
#
# Every run happens under a cleared environment with a scratch HOME/XDG tree, on
# a private server, stdin /dev/null and OPENCODE_DISABLE_MODELS_FETCH=1; no
# `timeout` wrapper (each case ends on its own: the stub answers the follow-up
# with a final text, and opencode gives up a failing request by itself;
# capture.py kills a run only past a 150 s deadline and records exit=KILLED).
# Nothing under the user's ~/.config/opencode, ~/.local/share/opencode or /etc is
# read or written.
set -eu
exec python3 "$(cd "$(dirname "$0")" && pwd)/capture.py" "$@"
