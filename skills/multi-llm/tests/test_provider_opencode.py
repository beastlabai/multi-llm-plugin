"""Tests for the OpenCode adapter.

One of the per-provider test files; helpers that several of them share live in
``provider_test_support.py``. See docs/development/providers.md.
"""

import json
import sys
import pytest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.providers.base import LLMProvider
from utils.retry_ladder import STATUS_AUTH_FAILED, STATUS_RATE_LIMITED
from utils.providers.opencode import OpenCodeProvider
from tests import opencode_fixtures as oc_pin
from tests.provider_test_support import (
    OC_429_EVENT,
    OC_429_STDERR,
    OC_GRADED_CAPTURES,
    _oc_event,
    _oc_stream,
)


class TestOpenCodeProvider:
    """Tests for the OpenCodeProvider class."""

    @pytest.fixture
    def provider(self):
        """Create an OpenCodeProvider instance."""
        return OpenCodeProvider()

    def test_name_property(self, provider):
        """Test that name property returns correct identifier."""
        assert provider.name == "opencode"

    def test_default_timeout(self, provider):
        """No per-adapter timeout: docs/configuration.md#provider-blocks."""
        from utils.providers.base import DEFAULT_TIMEOUT_S

        # The shared fallback; the timeout a run uses is providers.yaml's row.
        assert provider.default_timeout == DEFAULT_TIMEOUT_S

    def test_opencode_parse_ndjson_events(self, provider):
        """Parse NDJSON event stream with text events.

        OpenCode outputs newline-delimited JSON events.
        Text content is in events with type="text" and part.type="text".
        """
        json_data = [{"item": 1}, {"item": 2}]
        events = [
            {"type": "step_start", "step": "analyze"},
            {"type": "text", "part": {"type": "text", "text": json.dumps(json_data)}},
            {"type": "step_finish", "step": "analyze"}
        ]
        stdout = "\n".join(json.dumps(e) for e in events)

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == json_data

    def test_opencode_parse_ndjson_multiple_text_events(self, provider):
        """Parse NDJSON with multiple text events that concatenate."""
        events = [
            {"type": "text", "part": {"type": "text", "text": "[{\"id\":1}"}},
            {"type": "text", "part": {"type": "text", "text": ",{\"id\":2}]"}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events)

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == [{"id": 1}, {"id": 2}]

    def test_opencode_parse_ndjson_with_code_block(self, provider):
        """Parse NDJSON where text contains JSON in code block."""
        json_data = {"status": "success", "count": 5}
        text_content = f"""Here's the result:

```json
{json.dumps(json_data)}
```
"""
        events = [
            {"type": "text", "part": {"type": "text", "text": text_content}}
        ]
        stdout = "\n".join(json.dumps(e) for e in events)

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == json_data

    def test_opencode_parse_ndjson_no_text_events(self, provider):
        """Return error when no text events found in NDJSON stream."""
        events = [
            {"type": "step_start", "step": "init"},
            {"type": "tool_use", "tool": "read_file"},
            {"type": "step_finish", "step": "init"}
        ]
        stdout = "\n".join(json.dumps(e) for e in events)

        result = provider.parse_output(stdout, "")

        assert result["success"] is False
        assert "No text events found" in result["error"]
        assert "raw" in result

    def test_opencode_parse_ndjson_empty_text(self, provider):
        """Handle text events with empty content."""
        events = [
            {"type": "text", "part": {"type": "text", "text": ""}},
            {"type": "text", "part": {"type": "text", "text": "   "}}
        ]
        stdout = "\n".join(json.dumps(e) for e in events)

        result = provider.parse_output(stdout, "")

        assert result["success"] is False
        assert "Empty text response" in result["error"]

    def test_opencode_parse_ndjson_malformed_lines(self, provider):
        """Skip malformed JSON lines gracefully."""
        events = [
            {"type": "text", "part": {"type": "text", "text": "[1, 2, 3]"}},
        ]
        # Mix valid and invalid lines
        stdout = "not json\n" + json.dumps(events[0]) + "\nalso not json"

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == [1, 2, 3]

    def test_opencode_parse_ndjson_no_json_in_text(self, provider):
        """Handle text events that don't contain JSON."""
        events = [
            {"type": "text", "part": {"type": "text", "text": "Just plain text"}}
        ]
        stdout = "\n".join(json.dumps(e) for e in events)

        result = provider.parse_output(stdout, "")

        assert result["success"] is False
        assert "No valid JSON found" in result["error"]

    def test_opencode_parse_empty_stdout(self, provider):
        """Handle empty stdout."""
        result = provider.parse_output("", "")

        assert result["success"] is False
        assert "No text events found" in result["error"]

    #: Everything `build_command` renders before the model reference.
    HEAD = [
        "opencode", "run", "--standalone", "--format", "json",
        "--print-logs", "--log-level", "error", "--model",
    ]

    @pytest.mark.parametrize("model,reference", [
        ("claude-3", "claude-3"),
        ("openai/gpt-5.5", "openai/gpt-5.5"),
        ("opencode/big-pickle", "opencode/big-pickle"),
        ("openai/gpt-5.5:high", "openai/gpt-5.5#high"),
        # Not an effort: the whole token is the model's name.
        ("openrouter/vendor/model:free", "openrouter/vendor/model:free"),
        ("openrouter/vendor/model:free:low", "openrouter/vendor/model:free#low"),
    ])
    def test_the_exact_argv(self, provider, model, reference):
        """A private server, error-level logs on stderr, an effort as the model
        reference's `#variant` (2.x's only spelling), the prompt last."""
        assert provider.build_command("Generate code", model) == [
            *self.HEAD, reference, "Generate code",
        ]

    def test_opencode_reasoning_efforts_constant(self, provider):
        """Module-level REASONING_EFFORTS holds exactly the seven valid efforts,
        and each is rendered."""
        from utils.providers.opencode import REASONING_EFFORTS

        assert isinstance(REASONING_EFFORTS, frozenset)
        assert REASONING_EFFORTS == {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
        for effort in REASONING_EFFORTS:
            assert provider.build_command("p", f"openai/gpt-5.5:{effort}") == [
                *self.HEAD, f"openai/gpt-5.5#{effort}", "p",
            ]

    def test_every_command_that_talks_to_a_server_has_its_own(self, provider):
        """Without `--standalone` a command attaches to the account's shared
        service, which has neither the slot's credentials nor its config."""
        from utils.providers import opencode as oc
        from tests.model_catalogs import SOURCES

        argvs = [
            provider.build_command("p", "a/b"),
            provider.build_command_for_transport("p", "a/b", "stdin")[0],
            provider.build_agent_command("p", "a/b", "agent-readonly"),
            provider.build_agent_command("p", "a/b", "agent-write"),
            list(provider.auth_check),
            list(provider.models_cmd),
            list(oc.CONFIG_READ_ARGV),
            list(SOURCES["opencode"].command),
        ]
        for argv in argvs:
            assert "--standalone" in argv, argv
        # `--version` and `run --help` answer without one.
        assert provider.version_cmd == ("opencode", "--version")

    def test_no_1x_flag_is_rendered(self, provider):
        """2.x refuses each of these as a usage error."""
        for profile in ("agent-readonly", "agent-write"):
            argv = provider.build_agent_command("p", "a/b:high", profile)
            assert not {"--pure", "--variant", "ERROR"} & set(argv)

    def test_the_log_level_reaches_client_and_server(self, provider):
        """`--log-level` is the client half's; the private server reads the
        variable. Both lowercase: `ERROR` is a usage error on 2.x."""
        argv = provider.build_command("p", "a/b")
        assert "--print-logs" in argv
        assert argv[argv.index("--log-level") + 1] == "error"
        assert provider.get_env("a/b")["OPENCODE_LOG_LEVEL"] == "error"

    @pytest.mark.parametrize("stdout,stderr,expected", [
        ("opencode v2.6.7\n", "", "2.6.7"),
        ("opencode v2.10.0-beta.3\n", "", "2.10.0-beta.3"),
        ("1.19.6\n", "", "1.19.6"),  # what the floor refuses
        ("", "opencode v2.6.7\n", "2.6.7"),
        ("opencode\n", "", None),
        ("", "", None),
    ])
    def test_the_version_line_is_read(self, provider, stdout, stderr, expected):
        """The `v` in front of the major is not a word boundary, so the shared
        pattern would read `6.7`."""
        assert provider.parse_version(stdout, stderr) == expected

    def test_the_effort_of_a_capped_model_never_reaches_the_reference(
        self, provider, capsys
    ):
        """The one model measured to HANG on an effort is stripped, not dispatched.

        A capped model does not merely ignore it: it writes zero bytes and burns
        the whole slot timeout. So the suffix has to die before argv, on whichever
        route it arrived: a user-typed `--models opencode:<model>:high` and the
        host session's propagated picker variant both go through here. It is said
        once per model and effort, since a silently different effort is the defect
        this propagation exists to fix.
        """
        from utils.providers import opencode as oc

        oc.reset_hermetic_state()
        capped = "openrouter/deepseek/deepseek-v4-flash-0731"

        for _ in range(3):
            assert provider.build_command("Generate code", f"{capped}:low") == [
                *self.HEAD, capped, "Generate code",
            ]
        provider.build_command("Generate code", f"{capped}:high")

        lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
        assert len(lines) == 2, lines
        assert "#low" in lines[0] and capped in lines[0]
        assert "#high" in lines[1]

    def test_an_uncapped_model_keeps_the_effort_it_was_given(self, provider, capsys):
        """The cap is a fact about one model; nothing else loses its effort."""
        from utils.providers import opencode as oc

        oc.reset_hermetic_state()
        cmd = provider.build_command(
            "Generate code", "openrouter/~deepseek/deepseek-flash-latest:low"
        )
        assert cmd[-2] == "openrouter/~deepseek/deepseek-flash-latest#low"
        assert capsys.readouterr().err == ""

    @patch("shutil.which")
    def test_opencode_is_available_true(self, mock_which, provider):
        """Test is_available returns True when opencode is found."""
        mock_which.return_value = "/home/user/.local/bin/opencode"

        assert provider.is_available() is True
        mock_which.assert_called_once_with("opencode")

    @patch("shutil.which")
    def test_opencode_is_available_false(self, mock_which, provider):
        """Test is_available returns False when opencode is not found."""
        mock_which.return_value = None

        assert provider.is_available() is False
        mock_which.assert_called_once_with("opencode")


def _oc_text(text: str, part_id: str = "prt_1"):
    """A completed assistant text part — the shape carrying the reply."""
    return _oc_event("text", part={
        "id": part_id,
        "sessionID": "ses_TEST",
        "messageID": "msg_TEST",
        "type": "text",
        "text": text,
        "time": {"start": 1769172934123, "end": 1769172934123},
    })


def _oc_message(text: str, message_id: str):
    """A text part of the assistant message ``message_id``."""
    return _oc_event("text", part={"type": "text", "messageID": message_id, "text": text})


class TestOpenCodeRealSchema:
    """Tests pinned to the schema `opencode run --format json` really emits.

    The pre-existing tests used hand-rolled events shaped to match the parser
    — the same blind spot that let issue #2 (codex) reach production. These
    use the full envelope (`timestamp`, `sessionID`, `part.time`) taken from
    the CLI's own emitter and from recorded sessions.
    """

    @pytest.fixture
    def provider(self):
        return OpenCodeProvider()

    def test_full_envelope_stream_parses(self, provider):
        """The real event shape, envelope fields and all, still parses."""
        stdout = "\n".join([
            _oc_event("step_start", part={"id": "prt_0", "type": "step-start"}),
            _oc_text('[{"task": "ship", "verdict": "ready"}]'),
            _oc_event("step_finish", part={"id": "prt_2", "type": "step-finish"}),
        ])

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == [{"task": "ship", "verdict": "ready"}]

    def test_last_message_wins_over_earlier_draft(self, provider):
        """A draft quoted mid-run must not shadow the final answer.

        OpenCode emits one assistant message per step; recorded sessions reach
        47. Extracting from the concatenation returns the *first* match, so a
        narrated draft would be returned instead of the real answer.
        """
        stdout = "\n".join([
            _oc_text('Here is a first pass:\n\n```json\n[{"draft": true}]\n```\n', "prt_1"),
            _oc_text("Checking the files now...", "prt_2"),
            _oc_text('[{"draft": false, "final": true}]', "prt_3"),
        ])

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == [{"draft": False, "final": True}]

    def test_separate_messages_are_not_run_together(self, provider):
        """Consecutive messages are separated, not glued end-to-start."""
        stdout = "\n".join([
            _oc_text("No fenced JSON here", "prt_1"),
            _oc_text('trailing prose {"answer": 1} more prose', "prt_2"),
        ])

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == {"answer": 1}

    def test_reasoning_events_do_not_leak(self, provider):
        """`reasoning` events (only with --thinking) must never be treated as text."""
        stdout = "\n".join([
            _oc_event("reasoning", part={
                "id": "prt_r",
                "type": "reasoning",
                "text": '[{"leaked": "chain of thought"}]',
            }),
            _oc_text('[{"answer": true}]'),
        ])

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == [{"answer": True}]

    def test_tool_use_parts_do_not_leak(self, provider):
        """`tool_use` carries a part whose type is `tool`, not `text`."""
        stdout = "\n".join([
            _oc_event("tool_use", part={
                "id": "prt_t",
                "type": "tool",
                "tool": "read",
                "state": {"output": '[{"leaked": "tool output"}]'},
            }),
            _oc_text('[{"answer": true}]'),
        ])

        result = provider.parse_output(stdout, "")

        assert result["success"] is True
        assert result["data"] == [{"answer": True}]

    AUTH = _oc_event("error", error={
        "type": "provider.auth", "message": "API key is missing.", "status": 401})

    def test_error_event_has_no_part_key(self, provider):
        """`error` has no `part`; it must not crash the loop, and what it reports
        is surfaced instead of "No text events found"."""
        stdout = "\n".join([
            _oc_event("step_start", part={"id": "prt_0", "type": "step-start"}), self.AUTH,
        ])

        result = provider.parse_output(stdout, "")

        assert result["success"] is False
        assert "provider.auth: API key is missing." in result["error"]
        assert "No text events found" not in result["error"]

    def test_describe_failure_extracts_type_and_message(self, provider):
        assert provider.describe_failure(self.AUTH, "") == "provider.auth: API key is missing."
        assert provider.describe_failure(self.AUTH + "\n" + self.AUTH, "") == (
            "provider.auth: API key is missing.; provider.auth: API key is missing.")

    @pytest.mark.parametrize("error,expected", [
        ({"type": "provider.auth"}, "provider.auth"),
        ({"message": "boom"}, "boom"),
        ({"type": 7, "message": ["x"]}, None),
        ({}, None),
        ("boom", None),
        (None, None),
    ])
    def test_describe_failure_survives_a_partial_error(self, provider, error, expected):
        stdout = _oc_event("error", error=error)
        assert provider.describe_failure(stdout, "") == expected

    def test_describe_failure_none_without_error_event(self, provider):
        """A clean stream has nothing to add beyond the exit code, and stdout
        that is not a stream must not raise: it is a diagnostic path."""
        assert provider.describe_failure(_oc_text("[1]"), "") is None
        assert provider.describe_failure("not json at all\n\n", "") is None
        assert provider.describe_failure("", "") is None

    @pytest.mark.parametrize("case,expected", [
        ("auth_error", "provider.auth: Incorrect API key provided: sk-stub***."),
        ("quota_error", "provider.quota: You exceeded your current quota, please check your "
                        "plan and billing details."),
        ("retry_exhausted", "provider.rate-limit: Rate limit reached for stub-model on "
                            "requests per min. Please try again later."),
        ("cut_stream", "provider.invalid-output: OpenAI Chat stream ended without finish_reason"),
        ("no_credential", "provider.no-route: Model unavailable: google/gemini-2.5-flash"),
        ("invalid_model", "provider.no-route: Model unavailable: opencode/sonnet"),
        ("invalid_variant", "provider.no-route: Variant unavailable for stub/m: max"),
        ("bare_model", "unknown: Invalid model reference: justatoken"),
        ("retry_recovered", None),
        ("rejected_turn", None),
        ("run_review", None),
    ])
    def test_describe_failure_on_the_captures(self, provider, case, expected):
        stdout, stderr = oc_pin.read(case), oc_pin.read(case, ".stderr.txt")
        assert provider.describe_failure(stdout, stderr) == expected
        assert (expected is None) == (oc_pin.exit_code(case) == 0)

    @pytest.mark.parametrize("retries", [1, 5])
    def test_a_run_stopped_mid_retry_says_what_it_waited_on(self, provider, retries):
        """Killed while opencode was still re-sending: no `error` event yet, so
        the last `retry` is the reason, and the vendor's verdict."""
        stdout = _stopped_while_retrying(retries)
        assert provider.describe_failure(stdout, "") == (
            "Rate limit reached for stub-model on requests per min. Please try again "
            f"later. (opencode was still retrying, attempt {retries + 1})")
        assert provider.classify_failure(stdout, "", -9) == STATUS_RATE_LIMITED
        assert "still retrying" in provider.parse_output(stdout, "")["error"]


def _stopped_while_retrying(retries):
    """The `retry_exhausted` capture as a kill after ``retries`` would leave it."""
    lines = oc_pin.read("retry_exhausted").splitlines()
    at = [i for i, line in enumerate(lines) if '"type":"retry"' in line]
    return "\n".join(lines[:at[retries - 1] + 1]) + "\n"


OPENCODE_FIXTURES = oc_pin.ROOT


#: The rig's stream captures (`capture/<pin>/`) the adapter is graded on.
OC_STREAM_CASES = (
    "run_review", "rejected_turn", "question", "subagent_plan", "auth_error", "quota_error",
    "retry_recovered", "retry_exhausted", "cut_stream", "error_envelope", "no_credential",
    "invalid_model", "invalid_variant", "bare_model",
)


#: A provider's failure opencode is about to re-send.
OC_RETRY = _oc_event(
    "retry", timestamp=1, sessionID="ses_0", messageID="msg_0", attempt=2, nextRetryAt=2,
    error={"type": "provider.rate-limit", "message": "Too Many Requests", "status": 429},
)


class TestOpenCodeVendorText:
    """T2.1: opencode's classifier haystack is what the VENDOR wrote.

    opencode echoes the repository, not our prompt: `--format json` stdout
    carries every tool call's output. Run b38de8bb's validator grepped a plan
    discussing rate limits, ended without an answer, and was recorded
    `rate_limited` off that grep.
    """

    TOOL_WITH_PLAN_TEXT = _oc_event(
        "tool_use", timestamp=1, sessionID="ses_0",
        part={"type": "tool", "tool": "grep", "state": {
            "status": "completed",
            "output": "Line 12: the endpoint returns 429 when the rate limit is hit",
        }},
    )
    PROSE = _oc_event(
        "text", timestamp=2, sessionID="ses_0",
        part={"type": "text", "text": "The limiter returns 429 on a rate_limit hit."},
    )
    REASONING = _oc_event(
        "reasoning", timestamp=3, sessionID="ses_0",
        part={"type": "reasoning", "text": "rate limit exceeded? 429?"},
    )
    STEP_START = _oc_event("step_start", timestamp=0, sessionID="ses_0",
                           part={"type": "step-start"})
    STEP_FINISH = _oc_event("step_finish", timestamp=4, sessionID="ses_0",
                            part={"type": "step-finish", "reason": "tool-calls",
                                  "tokens": {"input": 429, "output": 1}})

    @pytest.fixture
    def provider(self):
        return OpenCodeProvider()

    @pytest.mark.parametrize("event_type", [
        "text", "tool_use", "reasoning", "step_start", "step_finish", "background_wait",
    ])
    def test_non_vendor_event_types_are_dropped(self, provider, event_type):
        line = {
            "text": self.PROSE, "tool_use": self.TOOL_WITH_PLAN_TEXT,
            "reasoning": self.REASONING, "step_start": self.STEP_START,
            "step_finish": self.STEP_FINISH,
            "background_wait": _oc_event("background_wait", note="429 rate limit"),
        }[event_type]
        stdout = "\n".join([line, OC_429_EVENT])
        assert provider.vendor_text(stdout, "") == (OC_429_EVENT, "")

    def test_error_events_unknown_types_and_non_json_lines_are_kept(self, provider):
        unknown = _oc_event("session_notice", note="429 rate limit")
        banner = "opencode: some non-JSON banner line"
        stdout = "\n".join([
            self.STEP_START, OC_429_EVENT, self.TOOL_WITH_PLAN_TEXT, unknown,
            banner, self.STEP_FINISH,
        ])
        reduced, _ = provider.vendor_text(stdout, "")
        assert reduced.splitlines() == [OC_429_EVENT, unknown, banner]

    def test_a_run_of_only_prose_and_tools_reduces_to_nothing(self, provider):
        """`""` is the accurate reduction of "opencode reported no error"."""
        stdout = "\n".join([self.STEP_START, self.TOOL_WITH_PLAN_TEXT,
                            self.PROSE, self.STEP_FINISH])
        assert provider.vendor_text(stdout, "err") == ("", "err")
        assert provider.classify_failure(stdout, "", 0) is None
        # The pre-T2.1 haystack read the tool output as a rate limit.
        assert LLMProvider.classify_failure(
            type("_Bare", (OpenCodeProvider,), {
                "vendor_text": LLMProvider.vendor_text,
            })(), stdout, "", 0
        ) == STATUS_RATE_LIMITED

    def test_a_retry_is_vendor_text_only_when_nothing_followed_it(self, provider):
        """One the run got past would record a finished run's 429 as its verdict;
        the last ones are what a stopped run was waiting on."""
        assert provider.vendor_text("\n".join([OC_RETRY, self.PROSE]), "") == ("", "")
        stdout = "\n".join([OC_RETRY, self.STEP_FINISH, OC_RETRY, OC_RETRY])
        assert provider.vendor_text(stdout, "") == (f"{OC_RETRY}\n{OC_RETRY}", "")
        assert provider.classify_failure(stdout, "", -9) == STATUS_RATE_LIMITED
        # The error that ends the run replaces them: it is the verdict.
        assert provider.vendor_text(f"{OC_RETRY}\n{OC_429_EVENT}", "") == (OC_429_EVENT, "")

    @pytest.mark.parametrize("line", ["PROSE", "TOOL_WITH_PLAN_TEXT", "STEP_START", "STEP_FINISH"])
    def test_a_retry_followed_by_a_cut_event_was_got_past_too(self, provider, line):
        cut = getattr(self, line)[:60]
        stdout = "\n".join([OC_RETRY, cut])
        assert provider.vendor_text(stdout, "") == ("", "")
        assert provider.classify_failure(stdout, "", -9) is None

    def test_an_end_cut_final_line_is_dropped(self, provider):
        cut = self.TOOL_WITH_PLAN_TEXT[:90]
        assert cut.startswith('{"type":"tool_use"')
        stdout = "\n".join([OC_429_EVENT, cut])
        assert provider.vendor_text(stdout, "") == (OC_429_EVENT, "")

    def test_an_end_cut_line_with_type_in_second_position_is_dropped(self, provider):
        """Key order is not guaranteed: the opener is found in any position."""
        line = json.dumps({
            "timestamp": 1790268175946, "type": "tool_use",
            "part": {"state": {"output": "the endpoint returns 429 on a rate limit"}},
        }, separators=(",", ":"))
        cut = line[:line.index("429") + 3]
        stdout = "\n".join([OC_429_EVENT, cut])
        assert provider.vendor_text(stdout, "") == (OC_429_EVENT, "")

    def test_a_cut_line_that_is_not_last_is_kept(self, provider):
        """Only the FINAL line can be a kill's cut; anything else is kept."""
        cut = self.TOOL_WITH_PLAN_TEXT[:90]
        stdout = "\n".join([cut, OC_429_EVENT])
        reduced, _ = provider.vendor_text(stdout, "")
        assert reduced.splitlines() == [cut, OC_429_EVENT]

    def test_a_beginning_cut_first_line_is_kept(self, provider):
        """A stored tail's first line carries no opener: kept, by design."""
        head_cut = self.TOOL_WITH_PLAN_TEXT[40:]
        stdout = "\n".join([head_cut, self.STEP_FINISH])
        reduced, _ = provider.vendor_text(stdout, "")
        assert reduced == head_cut

    @pytest.mark.parametrize("junk", [
        "", "   ", "not json at all", "Ran into this error: 429 rate limit exceeded",
        '{"unclosed": ', "[1, 2, 3]", "\x00\x01",
    ])
    def test_no_parseable_event_is_the_identity(self, provider, junk):
        assert provider.vendor_text(junk, "err") == (junk, "err")

    def test_a_raised_exception_is_the_identity(self, provider, monkeypatch):
        def boom(*_args, **_kwargs):
            raise RuntimeError("parser exploded")

        monkeypatch.setattr("utils.providers.opencode.json.loads", boom)
        stdout = "\n".join([self.TOOL_WITH_PLAN_TEXT, OC_429_EVENT])
        assert provider.vendor_text(stdout, "err") == (stdout, "err")

    def test_stderr_is_never_reduced(self, provider):
        stdout = "\n".join([self.TOOL_WITH_PLAN_TEXT, OC_429_EVENT])
        _, stderr = provider.vendor_text(stdout, OC_429_STDERR)
        assert stderr == OC_429_STDERR

    def test_the_reduction_only_ever_removes(self, provider):
        """Every committed opencode capture: a subsequence, and no stderr."""
        paths = sorted(
            p for p in list(OPENCODE_FIXTURES.iterdir())
            + list(oc_pin.CAPTURE.iterdir())
            if p.is_file() and p.suffix in (".txt", ".jsonl", ".json")
        )
        assert paths
        for path in paths:
            raw = path.read_bytes().decode("utf-8")
            reduced, stderr = provider.vendor_text(raw, "a stderr diagnosis")
            remaining = iter(raw)
            assert all(char in remaining for char in reduced), path.name
            assert stderr == "a stderr diagnosis", path.name


class _OpenCodeBaseHaystack(OpenCodeProvider):
    """opencode with the base haystack and no sentence of its own."""

    vendor_text = LLMProvider.vendor_text
    classify_failure = LLMProvider.classify_failure


class TestOpenCodeCapturesKeepTheirVerdict:
    """T2.4: a later change to `vendor_text` cannot move any committed capture."""

    @pytest.mark.parametrize(
        "row,stdout,stderr,exit_code,base,adapter", OC_GRADED_CAPTURES,
        ids=[row[0] for row in OC_GRADED_CAPTURES],
    )
    def test_base_and_adapter(self, row, stdout, stderr, exit_code, base, adapter):
        out, err = _oc_stream(stdout), _oc_stream(stderr)
        if stdout and stdout[0] == "rig":
            assert exit_code == oc_pin.exit_code(row)
        assert _OpenCodeBaseHaystack().classify_failure(out, err, exit_code) == base
        assert OpenCodeProvider().classify_failure(out, err, exit_code) == adapter

    @pytest.mark.parametrize(
        "case", sorted(json.loads(oc_pin.AUTH_LIST.read_text("utf-8"))["cases"])
    )
    def test_the_auth_list_capture_is_not_a_failure_either_way(self, case):
        """`auth_list.<pin>.json` is an auth probe, not a run; graded anyway."""
        data = oc_pin.auth_list(case)
        assert _OpenCodeBaseHaystack().classify_failure(data["stdout"], data["stderr"], 0) is None
        assert OpenCodeProvider().classify_failure(data["stdout"], data["stderr"], 0) is None

    def test_every_committed_capture_is_graded(self):
        """Every stream case of the rig joins the table, and nothing but the
        pin's two probe captures sits beside the rig (an older release's
        capture is removed when the pin moves, never kept beside it)."""
        graded = {
            spec[1].partition(".")[0] for row in OC_GRADED_CAPTURES for spec in row[1:3]
            if isinstance(spec, tuple) and spec[0] == "rig"
        }
        assert graded == set(OC_STREAM_CASES)
        for case in graded:
            assert oc_pin.capture(case).is_file(), case
        committed = {
            p.name for p in OPENCODE_FIXTURES.iterdir()
            if p.is_file() and p.suffix in (".txt", ".jsonl", ".json")
        }
        assert committed == {oc_pin.AUTH_LIST.name, oc_pin.CONFIG_LAYERS.name}
        releases = [
            p.name for p in (OPENCODE_FIXTURES / "capture").iterdir()
            if p.is_dir() and p.name[:1].isdigit()
        ]
        assert releases == [oc_pin.PIN]


class TestOpenCodeTypedErrors:
    """The verdict comes from opencode's own `error.type`, or from its sentence
    about a model reference it could not resolve; never from a tool's output."""

    @pytest.fixture
    def provider(self):
        return OpenCodeProvider()

    @pytest.mark.parametrize("kind,expected", [
        ("provider.auth", STATUS_AUTH_FAILED),
        ("provider.rate-limit", STATUS_RATE_LIMITED),
        ("provider.quota", STATUS_RATE_LIMITED),
        ("provider.invalid-output", None),
        ("unknown", None),
    ])
    def test_the_type_alone_decides(self, provider, kind, expected):
        """The message is the upstream's and says nothing here."""
        stdout = _oc_event("error", error={"type": kind, "message": "Upstream said no."})
        assert provider.classify_failure(stdout, "", 1) == expected

    @pytest.mark.parametrize("sentence", [
        "Model unavailable: opencode/sonnet",
        "Variant unavailable for stub/m: max",
        "Invalid model reference: justatoken",
    ])
    def test_an_unresolved_reference_is_an_invalid_model(self, provider, sentence):
        stdout = _oc_event("error", error={"type": "unknown", "message": sentence})
        assert provider.classify_failure(stdout, "", 1) == "invalid_model"
        # The same words in a tool's output are the repository's.
        quoted = _oc_event("tool_use", part={"type": "tool", "state": {
            "status": "completed", "output": sentence}})
        assert provider.classify_failure(quoted, "", 1) is None


class TestOpenCodeAuthList:
    """`auth list --standalone --format json`, which exits 0 either way."""

    @pytest.fixture
    def provider(self):
        return OpenCodeProvider()

    def test_the_probe_is_the_captured_command(self, provider):
        recorded = json.loads(oc_pin.AUTH_LIST.read_text("utf-8"))
        assert recorded["opencode_version"] == oc_pin.PIN
        assert list(provider.auth_check) == recorded["argv"]

    @pytest.mark.parametrize("case,expected", [
        ("empty", False),
        ("stored", True),
        ("stored_by_v1", True),
        ("env_only", True),
        ("stored_and_env", True),
        # Blind to a provider declared in config: `config_credential_source` asks.
        ("config_provider_only", False),
    ])
    def test_the_captures(self, provider, case, expected):
        run = oc_pin.auth_list(case)
        assert run["exit"] == 0
        assert provider.classify_auth_probe(run["stdout"], run["stderr"], 0) is expected

    @pytest.mark.parametrize("stdout", [
        "", "not json", "0 credentials", "null", "{}", '{"connections": []}', "[1]", "[null]",
        '[{"id": "x"}]', '[{"id": "x", "connections": []}]', '[{"id": "x", "connections": "y"}]',
        '[{"id": "x", "connections": [{}]}]', '[{"id": "x", "connections": [1]}]',
        # An id of its own: pytest puts the id in an environment variable, and
        # Windows takes no more than 32,767 characters in one.
        pytest.param("[" * 100000, id="too-deep"),
        *(json.dumps([{**entry, "connections": [{"type": "env"}]}])
          for entry in ({}, {"id": None}, {"id": 7}, {"id": ""}, {"id": "  "}, {"id": ["x"]},
                        {"id": {"a": 1}}, {"id": True})),
        *(json.dumps([{"id": "x", "connections": [{"type": kind}]}])
          for kind in (None, 1, True, "", "  ", {}, {"env": 1}, ["env"], "none", "expired",
                       "ENV", " env ")),
    ])
    def test_a_shape_this_release_does_not_print_is_unknown(self, provider, stdout):
        """Neither a clearance nor a refusal."""
        assert provider.classify_auth_probe(stdout, "", 0) is None

    def test_one_connected_entry_among_others_clears(self, provider):
        stdout = json.dumps([{"id": "a", "connections": []}, 7,
                             {"id": "b", "connections": [{"type": "env"}]}])
        assert provider.classify_auth_probe(stdout, "", 0) is True

    def test_a_non_zero_exit_is_the_base_rule(self, provider):
        assert provider.classify_auth_probe("[]", "", 1) == LLMProvider.classify_auth_probe(
            provider, "[]", "", 1)


class TestOpenCodeStreamCapturesOnThePin:
    """The parser is graded on the real binary's streams at the pin.

    opencode supports its newest release only: `min_version` and
    `verified_version` are one version, and the rig (`capture/run.sh`) captures
    these streams from that release offline, against a localhost stub, at every
    bump. So a stream-shape break on a new release surfaces here as a red test
    on the bump, rather than as a version number nobody moved.

    `run_review` scripts the shape of a real review turn (the D3 gate's 1.18.30
    `opencode/big-pickle` reviewer, 2026-09-11): four `step_start`/`step_finish`
    pairs, four `tool_use`s, two `text` parts, no `error` event, with that run's
    per-step token counts. The review itself went to a file, so the text is
    prose and `parse_output` reports no JSON — which is the correct reading of
    that stream, not a parser miss.
    """

    @pytest.fixture
    def provider(self):
        from utils.provider_registry import get_provider

        return get_provider("opencode")

    @pytest.fixture
    def review_stream(self):
        return oc_pin.read("run_review")

    def test_the_floor_is_the_capture_release(self, provider):
        assert provider.min_version == provider.verified_version == oc_pin.PIN

    def test_the_review_capture_is_a_real_event_stream(self, review_stream):
        events = [json.loads(line) for line in review_stream.splitlines() if line]
        kinds = [event["type"] for event in events]
        assert kinds.count("step_start") == 4
        assert kinds.count("step_finish") == 4
        assert kinds.count("tool_use") == 4
        assert kinds.count("text") == 2
        assert "error" not in kinds

    def test_usage_is_summed_over_every_step(self, provider, review_stream):
        """Reading the last step alone would under-report a multi-step run."""
        usage = provider.parse_usage(review_stream, "")
        assert usage == {
            "input_tokens": 11489,
            "output_tokens": 1764,
            "cached_input_tokens": 28928,
            "cost_usd": 0.0,
            "total_tokens": 13253,
            "tool_uses": 4,
        }

    def test_the_text_parts_are_read_in_order(self, provider, review_stream):
        result = provider.parse_output(review_stream, "")
        raw = str(result.get("raw") or "")
        assert raw.startswith("Now let me explore the codebase")
        assert "JSON written to" in raw
        # Prose, not an answer: the review went to the file the prompt named.
        assert result["success"] is False
        assert "No valid JSON" in str(result.get("error"))

    def test_a_clean_review_stream_reports_no_failure(self, provider, review_stream):
        assert provider.describe_failure(review_stream, "") is None
        assert provider.classify_failure(review_stream, "", 0) is None

    def test_a_rejected_permission_does_not_end_the_turn(self, provider):
        """Run b38de8bb's text (plan prose about rate limits in a tool output)
        beside a permission `run` rejects: the model gets the refusal and
        answers. Nothing about it is a failure."""
        stdout, stderr = oc_pin.read("rejected_turn"), oc_pin.read("rejected_turn", ".stderr.txt")
        assert "rate limit" in stdout and "rate_limit" in stdout and "429" in stdout
        assert "auto-rejecting" in stderr
        states = [e["part"]["state"]["status"] for e in oc_pin.events("rejected_turn")
                  if e["type"] == "tool_use"]
        assert states == ["completed", "error"]
        assert oc_pin.events("rejected_turn")[-1]["part"]["reason"] == "stop"
        assert provider.classify_failure(stdout, stderr, 0) is None
        assert provider.classify_structural(stdout, stderr, 0) is None
        assert provider.salvage_text(stdout) == "FINAL ANSWER"

    def test_the_answer_after_a_background_subagent_is_the_last_one(self, provider):
        """`run` waits for a background subagent and the model answers again."""
        kinds = [e["type"] for e in oc_pin.events("subagent_plan")]
        assert "background_wait" in kinds[:-2]
        assert set(kinds) <= OpenCodeProvider._EVENT_TYPES
        assert provider.salvage_text(oc_pin.read("subagent_plan")) == "FINAL ANSWER"

    def test_a_run_cut_while_it_waits_has_no_answer(self, provider):
        """What the model said before the wait is not its last word: it speaks
        again when the subagent is done. The captured stream, cut at each wait."""
        lines = oc_pin.read("subagent_plan").splitlines()
        waits = [i for i, line in enumerate(lines) if json.loads(line)["type"] == "background_wait"]
        spoken = [i for i, line in enumerate(lines) if json.loads(line)["type"] == "text"]
        assert waits and spoken[0] < waits[-1] < spoken[-1], "the capture shows both"
        for wait in waits:
            assert provider.salvage_text("\n".join(lines[:wait + 1])) == ""

    @pytest.mark.parametrize("after,expected", [
        ([], ""),
        ([_oc_event("step_start", part={"type": "step-start", "messageID": "msg_2"})], ""),
        ([_oc_message("[2]", "msg_2")], "[2]"),
        ([_oc_message("[2", "msg_2"), _oc_message("]", "msg_2")], "[2]"),
        # A second subagent, after the first one's answer.
        ([_oc_message("[2]", "msg_2"), _oc_event("background_wait")], ""),
    ])
    def test_the_draft_before_a_wait_is_never_salvaged(self, provider, after, expected):
        """A draft that would pass the salvage gate, so returning it would keep a
        reviewer's half-done list as its answer."""
        stream = "\n".join([_oc_message('[{"draft": true}]', "msg_1"),
                            _oc_event("background_wait"), *after])
        assert provider.salvage_text(stream) == expected

    def test_a_finished_run_may_still_answer_before_its_last_message(self, provider):
        """`parse_output` reads a run that ended by itself, and there an answer
        followed by a closing "All done." is the ordinary case, a wait in between
        included: the JSON is taken from the earlier message, on purpose. Salvage,
        which reads a run that was stopped, does not do this."""
        for between in ([], [_oc_event("background_wait")]):
            stream = "\n".join([_oc_message('```json\n[{"title": "t"}]\n```', "msg_1"),
                                *between, _oc_message("All done.", "msg_2")])
            result = provider.parse_output(stream, "")
            assert result["success"] is True and result["data"] == [{"title": "t"}]
            assert provider.salvage_text(stream) == "All done."

    def test_every_captured_event_type_is_known(self):
        """An unknown one would be vendor text."""
        for path in sorted(oc_pin.CAPTURE.glob("*.jsonl")):
            if path.name.endswith(".requests.jsonl"):
                continue
            kinds = {json.loads(line)["type"] for line in path.read_text("utf-8").splitlines()}
            assert kinds <= OpenCodeProvider._EVENT_TYPES, path.name
