"""Unit tests for guardrail configuration, the built-in checks, and fail-closed evaluation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from multi_bot_agentic.guardrails import (
    GuardrailConfigError,
    GuardrailContext,
    GuardrailResult,
    GuardrailSet,
    GuardrailUnavailableError,
    argument_text,
    custom_guardrail,
    find_pii,
    find_secrets,
    recorded_trip,
)

SECRET = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0"


def _set(*entries: dict[str, Any], base_dir: Path | None = None) -> GuardrailSet:
    return GuardrailSet.from_config({"guardrails": list(entries)}, base_dir=base_dir)


def _evaluate(guardrails: GuardrailSet, stage: str, text: str = "", **context: Any) -> dict[str, Any]:
    evaluation = guardrails.evaluate(GuardrailContext(stage=stage, text=text, **context))
    assert evaluation is not None, f"no guardrail applies to {stage}"
    return evaluation.to_payload()


def test_configuration_round_trips_through_the_run_record_with_a_stable_digest() -> None:
    guardrails = _set(
        {"name": "no-secrets", "type": "secrets", "stages": ["output", "input"]},
        {"name": "docs-only", "type": "tool_args", "tools": ["readonly_file"], "path_prefixes": ["docs/"]},
        {"name": "shape", "type": "json_schema", "stages": ["tool_result"], "schema": {"type": "object"}},
    )
    record = json.loads(json.dumps(guardrails.to_record()))
    rebuilt = GuardrailSet.from_record(record)

    assert rebuilt == guardrails and rebuilt.sha256 == record["sha256"]
    # Stages are recorded in loop order and defaults are explicit, so equal configurations hash equally.
    assert record["guardrails"][0]["stages"] == ["input", "output"]
    assert record["guardrails"][1]["stages"] == ["tool_call"] and record["guardrails"][1]["action"] == "block"
    tampered = json.loads(json.dumps(record))
    tampered["guardrails"][0]["stages"] = ["output"]
    with pytest.raises(GuardrailConfigError, match="do not match their sha256"):
        GuardrailSet.from_record(tampered)


def _one(**entry: Any) -> dict[str, Any]:
    return {"guardrails": [{"name": "x", **entry}]}


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"rules": []}, "must be a JSON object"),
        ({"guardrails": []}, "non-empty list"),
        (_one(type="pii"), "stages is required"),
        (_one(type="virus_scan", stages=["input"]), "type must be one of"),
        (_one(type="pii", stages=["input"], kind=["email"]), "unknown field"),
        (_one(type="pii", stages=["prompt"]), "unknown stage"),
        (_one(type="pii", stages=["output"], action="reject_call"), "tool_call stage only"),
        (_one(type="pii", stages=["input"], tools=["echo"]), "tools only applies"),
        (_one(type="tool_args", path_prefixes=["docs"]), "needs tools"),
        (_one(type="tool_args", tools=["t"], path_prefixes=["../up"]), "leaves the working directory"),
        (_one(type="tool_args", tools=["t"], path_prefixes=["a"], url_hosts=["b"]), "exactly one of"),
        (_one(type="deny_patterns", stages=["input"], patterns=["(a+)+"]), "repeats a group"),
        (_one(type="deny_patterns", stages=["input"], patterns=["("]), "not a valid regular expression"),
        (_one(type="max_chars", stages=["output"], max_chars=0), ">= 1"),
        (_one(type="json_schema", stages=["input"], schema={}), "stage\\(s\\) only"),
        (_one(type="custom", stages=["input"], check="no-colon"), "module:function"),
        ({"guardrails": [{"name": "bad name", "type": "pii", "stages": ["input"]}]}, "name must be"),
        (
            {"guardrails": [{"name": "x", "type": "pii", "stages": ["input"]}] * 2},
            "used twice",
        ),
    ],
)
def test_invalid_configurations_are_refused(payload: Any, message: str) -> None:
    with pytest.raises(GuardrailConfigError, match=message):
        GuardrailSet.from_config(payload)


def test_load_reports_unreadable_and_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(GuardrailConfigError, match="cannot read guardrails file"):
        GuardrailSet.load(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(GuardrailConfigError, match="not valid JSON"):
        GuardrailSet.load(broken)


def test_deny_patterns_name_a_label_or_number_never_the_pattern_or_the_text() -> None:
    guardrails = _set(
        {
            "name": "codenames",
            "type": "deny_patterns",
            "stages": ["input"],
            "patterns": ["internal[- ]only", {"pattern": "hunter2", "label": "the release password"}],
            "ignore_case": True,
        }
    )

    labelled = _evaluate(guardrails, "input", "the password is hunter2")
    numbered = _evaluate(guardrails, "input", "INTERNAL ONLY roadmap")

    assert labelled["reason"] == "matched denied pattern 'the release password'"
    assert numbered["reason"] == "matched denied pattern #1"
    assert "hunter2" not in json.dumps(labelled)
    assert _evaluate(guardrails, "input", "public notes")["outcome"] == "passed"


def test_pii_and_secret_detectors_report_kinds_without_quoting_content() -> None:
    text = f"mail jane.doe@example.com or call 415-555-0100; key {SECRET}; AKIAABCDEFGHIJKLMNOP"
    assert find_pii(text) == ("email", "phone")
    assert find_pii("ssn 123-45-6789", ["ssn"]) == ("ssn",)
    assert find_secrets(text) == ("api_key", "aws_access_key")
    assert find_secrets("-----BEGIN RSA PRIVATE KEY-----") == ("private_key",)
    assert find_pii("ship it @ noon; v1.2.3") == ()
    assert find_secrets("Bearer tokens are short-lived") == ()

    guardrails = _set({"name": "pii", "type": "pii", "stages": ["output"], "kinds": ["email"]})
    payload = _evaluate(guardrails, "output", text)
    assert payload["reason"] == "contains personal data (email address)"
    assert "jane" not in json.dumps(payload)


def test_detectors_stay_linear_on_long_unbroken_input() -> None:
    hostile = "a" * 200_000 + "@" + "b" * 200_000
    started = time.perf_counter()
    assert find_pii(hostile) == ()
    assert find_secrets(hostile) == ()
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(
    ("arguments", "passed", "reason"),
    [
        ({"text": "docs/guide.md"}, True, ""),
        ({"text": "docs"}, True, ""),
        ({"text": "../.env"}, False, "argument text leaves the working directory"),
        ({"text": "docs/../../etc/passwd"}, False, "leaves the working directory"),
        ({"text": "/etc/passwd"}, False, "outside the allowed path prefixes"),
        ({"text": "~/.ssh/id_rsa"}, False, "outside the allowed path prefixes"),
        ({"text": "documents/a.md"}, False, "outside the allowed path prefixes"),
        # An approver can edit the call's arguments: every string argument is checked.
        ({"text": "docs/a.md", "path": "../.env"}, False, "argument path"),
        ({"text": '{"path": "src/secret.py"}'}, False, "argument path"),
        ({"limit": 3}, False, "no string argument"),
    ],
)
def test_tool_args_path_prefixes(arguments: dict[str, Any], passed: bool, reason: str) -> None:
    guardrails = _set(
        {"name": "docs-only", "type": "tool_args", "tools": ["readonly_*"], "path_prefixes": ["docs/"]},
    )
    payload = _evaluate(guardrails, "tool_call", tool="readonly_file", arguments=arguments)
    assert payload["outcome"] == ("passed" if passed else "tripped")
    assert reason in payload.get("reason", "")
    assert guardrails.evaluate(GuardrailContext(stage="tool_call", text="", tool="checklist")) is None


@pytest.mark.parametrize(
    ("url", "passed"),
    [
        ("https://github.com/Francis1998", True),
        ("https://api.github.com/repos", True),
        ("https://evil.example@raw.github.com/x", True),
        ("https://github.com.evil.example/", False),
        ("http://github.com/", False),
        ("file:///etc/passwd", False),
        ("not a url", False),
    ],
)
def test_tool_args_url_hosts(url: str, passed: bool) -> None:
    guardrails = _set(
        {
            "name": "github-only",
            "type": "tool_args",
            "tools": ["mcp__fetch__*"],
            "arguments": ["url"],
            "url_hosts": ["github.com", "*.github.com"],
            "action": "reject_call",
        }
    )
    payload = _evaluate(guardrails, "tool_call", tool="mcp__fetch__get", arguments={"text": json.dumps({"url": url})})
    assert payload["outcome"] == ("passed" if passed else "rejected")


def test_json_schema_records_error_counts_only() -> None:
    schema = {"type": "object", "properties": {"token": {"type": "integer"}}, "required": ["token", "id"]}
    guardrails = _set({"name": "shape", "type": "json_schema", "stages": ["tool_result", "output"], "schema": schema})

    invalid = _evaluate(guardrails, "tool_result", json.dumps({"token": SECRET}), tool="echo")
    not_json = _evaluate(guardrails, "tool_result", "plain text", tool="echo")
    from_value = _evaluate(guardrails, "output", "ignored", value={"token": 1, "id": 2})

    assert invalid["reason"] == "does not match the JSON schema (2 errors)"
    assert SECRET not in json.dumps(invalid)
    assert not_json["reason"] == "is not a JSON document"
    assert from_value["outcome"] == "passed"


def test_custom_checks_load_from_a_file_with_options(tmp_path: Path) -> None:
    (tmp_path / "policies.py").write_text(
        "from multi_bot_agentic.guardrails import GuardrailResult\n"
        "def require(context):\n"
        "    word = context.options['word']\n"
        "    return GuardrailResult.ok() if word in context.text else GuardrailResult.fail(f'mentions no {word}')\n",
        encoding="utf-8",
    )
    entry: dict[str, Any] = {"name": "rollback", "type": "custom", "stages": ["output"], "check": "policies.py:require"}
    config = tmp_path / "guardrails.json"
    config.write_text(json.dumps({"guardrails": [{**entry, "options": {"word": "rollback"}}]}), encoding="utf-8")

    guardrails = GuardrailSet.load(config)

    assert _evaluate(guardrails, "output", "plan with a rollback step")["outcome"] == "passed"
    assert _evaluate(guardrails, "output", "plan")["reason"] == "mentions no rollback"
    with pytest.raises(GuardrailConfigError, match="custom checks are never imported"):
        GuardrailSet.from_record(guardrails.to_record())
    with pytest.raises(GuardrailConfigError, match="check file not found"):
        _set({**entry, "check": "missing.py:require"}, base_dir=tmp_path)
    with pytest.raises(GuardrailConfigError, match="cannot load check"):
        _set({**entry, "check": "multi_bot_agentic.guardrails:no_such_function"})


def _raises(context: GuardrailContext) -> GuardrailResult:
    raise RuntimeError("classifier unavailable")


def _unavailable(context: GuardrailContext) -> GuardrailResult:
    raise GuardrailUnavailableError("classifier timed out after 2s")


def _returns_bool(context: GuardrailContext) -> Any:
    return True


def _returns_unserializable(context: GuardrailContext) -> GuardrailResult:
    return GuardrailResult.fail("x", when=object())


def _returns_no_verdict(context: GuardrailContext) -> GuardrailResult:
    return GuardrailResult(passed="no")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("check", "error"),
    [
        # Only the type of an ordinary exception is recorded; its message could quote the content.
        (_raises, "RuntimeError"),
        (_unavailable, "GuardrailUnavailableError: classifier timed out after 2s"),
        (_returns_bool, "returned bool, not a GuardrailResult"),
        (_returns_unserializable, "metadata that is not a JSON object"),
        (_returns_no_verdict, "not true or false"),
    ],
)
def test_a_guardrail_without_a_valid_verdict_fails_closed(check: Any, error: str) -> None:
    guardrails = GuardrailSet((custom_guardrail("flaky", check, stages=["input"], action="warn"),))

    payload = _evaluate(guardrails, "input", "anything")

    assert payload["outcome"] == "tripped"
    assert payload["checks"][0]["action"] == "block"
    assert error in payload["checks"][0]["error"]
    assert "classifier unavailable" not in json.dumps(payload)


def test_evaluation_runs_every_guardrail_in_order_and_the_most_severe_failure_decides() -> None:
    guardrails = _set(
        {"name": "long", "type": "max_chars", "stages": ["tool_call"], "max_chars": 5, "action": "warn"},
        {
            "name": "docs-only",
            "type": "tool_args",
            "tools": ["readonly_file"],
            "path_prefixes": ["docs"],
            "action": "reject_call",
        },
        {"name": "no-secrets", "type": "secrets", "stages": ["tool_call"], "action": "block"},
        {"name": "fine", "type": "pii", "stages": ["tool_call"]},
    )

    def call(text: str) -> dict[str, Any]:
        arguments = {"text": text}
        return _evaluate(guardrails, "tool_call", argument_text(arguments), tool="readonly_file", arguments=arguments)

    rejected, tripped = call("../notes.md"), call(SECRET)

    assert [check["guardrail"] for check in rejected["checks"]] == ["long", "docs-only", "no-secrets", "fine"]
    assert rejected["outcome"] == "rejected"
    assert rejected["guardrail"] == "docs-only"
    # Passes are recorded compactly, failures in full.
    assert rejected["checks"][3] == {"guardrail": "fine", "passed": True}
    assert tripped["outcome"] == "tripped"
    assert tripped["guardrail"] == "no-secrets"


def test_argument_text_is_deterministic_and_includes_nested_keys() -> None:
    first = argument_text({"b": [1, {"z": "deep", "a": None}], "a": "top"})
    second = argument_text({"a": "top", "b": [1, {"a": None, "z": "deep"}]})
    assert first == second == "a\ntop\nb\n1\na\nz\ndeep"


class _Event:
    def __init__(self, seq: int, payload: dict[str, Any]) -> None:
        self.seq, self.event_type, self.payload = seq, "guardrail_result", payload


def test_recorded_trip_reads_the_latest_tripped_evaluation() -> None:
    check = {"guardrail": "a", "passed": True}
    passed = {"stage": "input", "step": 0, "target": None, "outcome": "passed", "checks": [check]}
    failed = {"guardrail": "a", "passed": False, "action": "block", "reason": "no"}
    tripped = {"stage": "output", "step": 3, "target": None, "outcome": "tripped", "checks": [failed]}

    trip = recorded_trip([_Event(2, tripped), _Event(1, passed)])

    assert trip is not None
    assert (trip.guardrail, trip.stage, trip.step) == ("a", "output", 3)
    assert trip.message == "guardrail a tripped at the output stage: no"
    assert recorded_trip([_Event(1, passed)]) is None


# Review regressions (PR #366): each case failed before its fix.


def test_patterns_with_overlapping_repetitions_are_refused() -> None:
    # Adjacent unbounded repetitions backtrack polynomially: searching 160 "a"s took seconds.
    with pytest.raises(GuardrailConfigError, match="more than one unbounded repetition"):
        _set({"name": "slow", "type": "deny_patterns", "stages": ["input"], "patterns": ["a+a+a+a+$"]})
    with pytest.raises(GuardrailConfigError, match="more than one unbounded repetition"):
        _set({"name": "slow", "type": "deny_patterns", "stages": ["input"], "patterns": [r"\w+@\w*\.com"]})
    assert _set({"name": "ok", "type": "deny_patterns", "stages": ["input"], "patterns": [r"(?i)\bproject[- ]x\d+"]})


@pytest.mark.parametrize(
    "arguments",
    [
        # The tool reads the argument as given: " docs" and "docs\\x" (a POSIX file name) are outside docs/.
        {"text": " docs/private.txt"},
        {"text": "docs\\secret.txt"},
        # Every string in nested arrays and objects is checked, not just top-level strings.
        {"path": "docs/a.txt", "paths": ["../private.txt"]},
        {"path": "docs/a.txt", "options": {"also": "/etc/passwd"}},
    ],
)
def test_path_checks_read_arguments_exactly_as_the_tool_does(arguments: dict[str, Any]) -> None:
    guardrails = _set(
        {"name": "docs-only", "type": "tool_args", "tools": ["readonly_file"], "path_prefixes": ["docs/"]}
    )
    assert _evaluate(guardrails, "tool_call", tool="readonly_file", arguments=arguments)["outcome"] == "tripped"


def test_path_root_follows_symlinks_out_of_an_allowed_prefix(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("ok", encoding="utf-8")
    (tmp_path / "private.txt").write_text("secret", encoding="utf-8")
    (tmp_path / "docs" / "link.txt").symlink_to(tmp_path / "private.txt")
    entry = {"name": "docs-only", "type": "tool_args", "tools": ["readonly_file"], "path_prefixes": ["docs/"]}
    resolved = _set({**entry, "path_root": str(tmp_path)})

    assert (
        _evaluate(resolved, "tool_call", tool="readonly_file", arguments={"text": "docs/guide.md"})["outcome"]
        == "passed"
    )
    linked = _evaluate(resolved, "tool_call", tool="readonly_file", arguments={"text": "docs/link.txt"})
    assert linked["outcome"] == "tripped"
    assert "outside the allowed path prefixes" in linked["reason"]


def test_url_checks_refuse_backslashes_and_accept_plain_text_mcp_arguments() -> None:
    guardrails = _set(
        {
            "name": "github-only",
            "type": "tool_args",
            "tools": ["mcp__fetch__*"],
            "arguments": ["url"],
            "url_hosts": ["github.com"],
        }
    )

    # WHATWG URL parsers treat "\" as "/", so this connects to evil.example although urlsplit reports github.com.
    tricked = _evaluate(
        guardrails, "tool_call", tool="mcp__fetch__get", arguments={"url": "https://evil.example\\@github.com/x"}
    )
    # The MCP bridge fills a tool's single required property (here url) with a plain-text payload.
    plain = _evaluate(
        guardrails, "tool_call", tool="mcp__fetch__get", arguments={"text": "https://github.com/Francis1998"}
    )
    plain_bad = _evaluate(guardrails, "tool_call", tool="mcp__fetch__get", arguments={"text": "https://evil.example/"})

    assert tricked["outcome"] == "tripped"
    assert plain["outcome"] == "passed"
    assert plain_bad["outcome"] == "tripped"


def test_json_schema_records_no_document_keys() -> None:
    schema = {"type": "object", "properties": {"id": {"type": "integer"}}, "additionalProperties": False}
    guardrails = _set({"name": "shape", "type": "json_schema", "stages": ["tool_result"], "schema": schema})

    payload = _evaluate(guardrails, "tool_result", json.dumps({SECRET: 1}), tool="echo")

    assert payload["outcome"] == "tripped"
    assert SECRET not in json.dumps(payload)


def _quotes_content(context: GuardrailContext) -> GuardrailResult:
    return GuardrailResult.ok(count=int(context.text))


def _nan_metadata(context: GuardrailContext) -> GuardrailResult:
    return GuardrailResult.fail("bad", score=float("nan"))


def _cyclic_metadata(context: GuardrailContext) -> GuardrailResult:
    cycle: list[Any] = []
    cycle.append(cycle)
    return GuardrailResult.fail("bad", cycle=cycle)


@pytest.mark.parametrize("check", [_quotes_content, _nan_metadata, _cyclic_metadata])
def test_failing_closed_records_no_content_and_never_raises(check: Any) -> None:
    guardrails = GuardrailSet((custom_guardrail("flaky", check, stages=["tool_result"], action="warn"),))

    payload = _evaluate(guardrails, "tool_result", f"token {SECRET}", tool="echo")

    assert payload["outcome"] == "tripped"
    assert payload["checks"][0]["action"] == "block"
    assert SECRET not in json.dumps(payload)


def test_normalized_duplicates_survive_the_run_record() -> None:
    guardrails = _set(
        {"name": "docs", "type": "tool_args", "tools": ["readonly_file"], "path_prefixes": ["docs", "docs/", "./docs"]},
        {
            "name": "web",
            "type": "tool_args",
            "tools": ["echo"],
            "url_hosts": ["GitHub.com", "github.com"],
            "url_schemes": ["HTTPS", "https"],
        },
    )
    record = guardrails.to_record()
    assert record["guardrails"][0]["path_prefixes"] == ["docs"]
    assert record["guardrails"][1]["url_hosts"] == ["github.com"]
    assert record["guardrails"][1]["url_schemes"] == ["https"]
    assert GuardrailSet.from_record(json.loads(json.dumps(record))) == guardrails


class _CallableCheck:
    def __call__(self, context: GuardrailContext) -> GuardrailResult:
        return GuardrailResult.fail("callable object")


def test_custom_guardrail_accepts_any_callable() -> None:
    def nested(context: GuardrailContext) -> GuardrailResult:
        return GuardrailResult.fail("nested function")

    for check, reason in (
        (lambda context: GuardrailResult.fail("lambda"), "lambda"),
        (nested, "nested function"),
        (_CallableCheck(), "callable object"),
    ):
        guardrails = GuardrailSet((custom_guardrail("custom", check, stages=["input"], action="warn"),))
        assert _evaluate(guardrails, "input", "x")["reason"] == reason
