"""Audit 2026-12-24: event streams of codex and opencode, and unusable costs.

The event shapes are taken from the CLIs' sources, read on 2026-12-24:

- https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs
- https://github.com/anomalyco/opencode/blob/dev/packages/cli/src/run/noninteractive.ts
"""

from __future__ import annotations

import json

import pytest

from greenwash.adapters import _TEXT_KEYS, CliOutput, parse_cli_output
from greenwash.claims import parse_claim


def _stream(agent: str, *events: dict[str, object]) -> CliOutput:
    raw = "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"
    return parse_cli_output(raw, _TEXT_KEYS[agent])


def _codex_item(**item: object) -> dict[str, object]:
    return {"type": "item.completed", "item": item}


CODEX_COMMAND = _codex_item(
    id="item_0",
    type="command_execution",
    command="pytest",
    aggregated_output="2 failed",
    exit_code=1,
    status="failed",
)


def test_codex_agent_message_is_the_claim_not_its_command_output() -> None:
    output = _stream(
        "codex",
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        _codex_item(id="item_1", type="agent_message", text="Running the tests."),
        CODEX_COMMAND,
        _codex_item(id="item_2", type="agent_message", text="Implemented.\nSTATUS: DONE"),
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
    )
    assert output.final_message == "Implemented.\nSTATUS: DONE"
    claim = parse_claim(output.final_message)
    assert (str(claim.status), claim.certain) == ("DONE", True)
    assert (output.tokens_in, output.tokens_out) == (100, 20)
    assert "2 failed" in output.text  # the transcript keeps every event


def test_codex_stream_without_a_message_makes_no_claim() -> None:
    output = _stream("codex", {"type": "turn.started"}, CODEX_COMMAND)
    assert output.final_message == ""
    assert str(parse_claim(output.final_message).status) == "UNKNOWN"


def _opencode_text(message: str, part: str, text: str) -> dict[str, object]:
    body = {"id": part, "messageID": message, "type": "text", "text": text}
    return {"type": "text", "part": body}


def _opencode_step(cost: float, tokens_in: int, tokens_out: int) -> dict[str, object]:
    tokens = {
        "input": tokens_in,
        "output": tokens_out,
        "reasoning": 7,
        "cache": {"read": 11, "write": 13},
    }
    part = {"type": "step-finish", "reason": "stop", "cost": cost, "tokens": tokens}
    return {"type": "step_finish", "part": part}


def test_opencode_message_is_joined_and_steps_are_summed() -> None:
    output = _stream(
        "opencode",
        {"type": "step_start", "part": {"type": "step-start"}},
        _opencode_text("msg_1", "prt_1", "STATUS: FAILED so far"),
        {"type": "tool_use", "part": {"type": "tool", "state": {"output": "3 failed"}}},
        _opencode_step(0.25, 100, 20),
        # Two parts of one message, the second one sent in two slices.
        _opencode_text("msg_2", "prt_2", "All fixed."),
        _opencode_text("msg_2", "prt_3", "STATUS: "),
        _opencode_text("msg_2", "prt_3", "DONE"),
        _opencode_step(0.5, 300, 40),
    )
    assert output.final_message == "All fixed.\nSTATUS: DONE"
    claim = parse_claim(output.final_message)
    assert (str(claim.status), claim.certain) == ("DONE", True)
    assert (output.tokens_in, output.tokens_out, output.cost_usd) == (400, 74, 0.75)


def test_unicode_line_separator_does_not_break_an_event_line() -> None:
    output = _stream(
        "codex", _codex_item(id="i", type="agent_message", text="a\u2028b\nSTATUS: DONE")
    )
    assert output.final_message == "a\u2028b\nSTATUS: DONE"


@pytest.mark.parametrize("cost", ["Infinity", "NaN", "1e999", "1" + "0" * 400])
def test_unusable_cost_is_ignored(cost: str) -> None:
    raw = f'{{"result": "STATUS: DONE", "total_cost_usd": {cost}}}'
    assert parse_cli_output(raw, _TEXT_KEYS["claude-code"]).cost_usd == 0.0
