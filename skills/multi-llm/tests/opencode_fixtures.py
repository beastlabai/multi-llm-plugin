"""Where the opencode captures for the one supported release live.

opencode supports its newest release only, and that release is both
``OpenCodeProvider.min_version`` and ``verified_version`` (the pin). Every
capture the adapter is graded on is named for the pin, so a bump
(``make opencode-bump VERSION=<x.y.z>``) re-captures them under the new name and
every consumer here follows with no edit:

* ``capture/<pin>/<case>.*`` — the offline rig (``capture/run.sh``): the
  permission cases plus the parser's stream cases (``run_review``,
  ``rejected_turn``, ``auth_error``, ``retry_exhausted``, …; SCHEMA.md there);
* ``auth_list.<pin>.json`` — ``auth_list_capture.py``;
* ``config_layers.<pin>.json`` — ``config_layers_capture.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

from utils.providers.opencode import OpenCodeProvider

PIN = OpenCodeProvider.verified_version
ROOT = Path(__file__).parent / "fixtures" / "opencode"
CAPTURE = ROOT / "capture" / PIN
AUTH_LIST = ROOT / f"auth_list.{PIN}.json"
CONFIG_LAYERS = ROOT / f"config_layers.{PIN}.json"


def capture(case: str, suffix: str = ".jsonl") -> Path:
    """``capture/<pin>/<case><suffix>``: ``.jsonl`` is stdout, ``.stderr.txt`` stderr."""
    return CAPTURE / f"{case}{suffix}"


def read(case: str, suffix: str = ".jsonl") -> str:
    return capture(case, suffix).read_bytes().decode("utf-8")


def exit_code(case: str) -> int:
    """What the captured run exited with (``exit=N``)."""
    return int(read(case, ".exit.txt").strip().removeprefix("exit="))


def events(case: str) -> list:
    return [json.loads(line) for line in read(case).splitlines() if line.strip()]


def config_layers(case: str) -> str:
    """One ``config_layers`` case as the route printed it: a JSON array."""
    recorded = json.loads(CONFIG_LAYERS.read_text(encoding="utf-8"))
    return json.dumps(recorded["cases"][case]["layers"])


def auth_list(case: str) -> dict:
    """One ``auth_list`` case: ``exit``, ``stdout``, ``stderr``."""
    return json.loads(AUTH_LIST.read_text(encoding="utf-8"))["cases"][case]
