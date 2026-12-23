"""The helpers several provider test files share.

Imported by the ``test_provider_*.py`` files; not a test module itself.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.providers.base import LLMProvider
from tests import opencode_fixtures as oc_pin


def _envelope_sweep_names():
    """Every provider id in the registry, resolved at class-definition time.

    A local twin of `_registered_provider_names()` below: `@pytest.mark.parametrize`
    evaluates its argument while a class body runs, so a class that uses this one
    cannot wait on a later definition.
    """
    from utils.provider_registry import _PROVIDERS

    return sorted(_PROVIDERS)


def _registered_provider_names():
    """Every provider id in the registry, so the sweeps below cannot miss a new one."""
    from utils.provider_registry import _PROVIDERS

    return list(_PROVIDERS)


C1_FIXTURES = Path(__file__).parent / "fixtures"


def _c1_capture(provider, name):
    return (C1_FIXTURES / provider / name).read_bytes().decode("utf-8")


def _c1_adapter(provider):
    from utils.provider_registry import _PROVIDERS

    return _PROVIDERS[provider]


def _c1_without_the_hook(monkeypatch, provider):
    """Put one adapter back on the pre-C1 haystack, in place."""
    monkeypatch.setattr(type(_c1_adapter(provider)), "vendor_text",
                        LLMProvider.vendor_text)


def _oc_event(event_type, **fields):
    """One compact `run --format json` line, `type` first like opencode writes."""
    return json.dumps({"type": event_type, **fields}, separators=(",", ":"))


#: A vendor `error` event carrying a 429, in the shape `describe_failure` reads.
OC_429_EVENT = _oc_event(
    "error", timestamp=1, sessionID="ses_0",
    error={"type": "provider.rate-limit", "message": "Rate limit exceeded", "status": 429},
)


#: A `--print-logs` stderr line for a real opencode 429.
OC_429_STDERR = (
    'timestamp=x level=ERROR run=0 message="Failed to drain Session" '
    'cause="AI.Error: Too Many Requests"\n'
)


#: T2.4: every parser capture of the rig, graded through `classify_failure` with
#: the base haystack (identity `vendor_text`, no sentence of opencode's own) and
#: with the adapter's. Three kinds of cell move: a tool output or a recovered
#: `retry` that quotes a rate limit is no verdict, and an unresolved model
#: reference is one. `stdout`/`stderr` name fixture files (or carry literal
#: synthetic text); `None` is an empty stream.
OC_GRADED_CAPTURES = (
    # id,                    stdout,                     stderr,                            exit, base,            adapter
    ("run_review",          ("rig", "run_review"),      ("rig", "run_review.stderr"),      0,    None,            None),
    ("rejected_turn",       ("rig", "rejected_turn"),   ("rig", "rejected_turn.stderr"),   0,    "rate_limited",  None),
    ("question",            ("rig", "question"),        ("rig", "question.stderr"),        0,    None,            None),
    ("subagent_plan",       ("rig", "subagent_plan"),   ("rig", "subagent_plan.stderr"),   0,    None,            None),
    ("retry_recovered",     ("rig", "retry_recovered"), ("rig", "retry_recovered.stderr"), 0,    "rate_limited",  None),
    ("auth_error",          ("rig", "auth_error"),      ("rig", "auth_error.stderr"),      1,    "auth_failed",   "auth_failed"),
    ("quota_error",         ("rig", "quota_error"),     ("rig", "quota_error.stderr"),     1,    "rate_limited",  "rate_limited"),
    ("retry_exhausted",     ("rig", "retry_exhausted"), ("rig", "retry_exhausted.stderr"), 1,    "rate_limited",  "rate_limited"),
    ("cut_stream",          ("rig", "cut_stream"),      ("rig", "cut_stream.stderr"),      1,    None,            None),
    ("error_envelope",      ("rig", "error_envelope"),  ("rig", "error_envelope.stderr"),  1,    None,            None),
    ("no_credential",       ("rig", "no_credential"),   ("rig", "no_credential.stderr"),   1,    None,            "invalid_model"),
    ("invalid_model",       ("rig", "invalid_model"),   ("rig", "invalid_model.stderr"),   1,    None,            "invalid_model"),
    ("invalid_variant",     ("rig", "invalid_variant"), ("rig", "invalid_variant.stderr"), 1,    None,            "invalid_model"),
    ("bare_model",          ("rig", "bare_model"),      ("rig", "bare_model.stderr"),      1,    "invalid_model", "invalid_model"),
    ("synthetic 429 event", ("literal", OC_429_EVENT),  None,                              1,    "rate_limited",  "rate_limited"),
    ("synthetic 429 stderr", None,                      ("literal", OC_429_STDERR),        1,    "rate_limited",  "rate_limited"),
)


def _oc_stream(spec):
    if spec is None:
        return ""
    kind, value = spec
    if kind == "rig":
        case, _, stream = value.partition(".")
        return oc_pin.read(case, ".stderr.txt" if stream == "stderr" else ".jsonl")
    return value
