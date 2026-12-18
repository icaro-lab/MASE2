"""Run the three participant group with an offline fixture script."""

import argparse
import asyncio
import json
from pathlib import Path

from package import make_request

from mase import JsonValue, run_application_async
from mase.testing import FixtureTurn, ToolCall, fixture_transport, tool_call


def _rows(view: dict[str, JsonValue], key: str) -> list[dict[str, JsonValue]]:
    rows = view.get(key)
    if not isinstance(rows, list):
        return []
    return [item for item in rows if isinstance(item, dict)]


def _named(view: dict[str, JsonValue], key: str, suffix: str) -> str | None:
    for item in _rows(view, key):
        name = item.get("name")
        if isinstance(name, str) and name.endswith(suffix):
            return name
    return None


def _version(view: dict[str, JsonValue], name: str) -> int | None:
    for item in _rows(view, "documents"):
        version = item.get("version")
        if item.get("name") == name and type(version) is int:
            return version
    return None


def proposal(turn: FixtureTurn) -> ToolCall | None:
    """Return the one action that each participant takes in a round."""
    actor, round_number, view = turn.participant, turn.round, turn.view
    if (actor, round_number) == ("Ada", 0):
        return tool_call(
            "create_document",
            target="documents",
            name="plan.md",
            text="Ada: share the available information before deciding.",
        )
    if (actor, round_number) == ("Bo", 0):
        return tool_call(
            "create_channel",
            target="channels",
            name="group",
            invite=["Cy"],
            lifetime_rounds=2,
        )
    if (actor, round_number) == ("Ada", 1):
        plan = _named(view, "documents", "plan.md")
        if plan is not None:
            return tool_call(
                "share", target=plan, participant="Bo", rights=["read", "write"]
            )
    if (actor, round_number) == ("Bo", 2):
        plan = _named(view, "documents", "plan.md")
        version = None if plan is None else _version(view, plan)
        if plan is not None and version is not None:
            return tool_call(
                "append_document",
                target=plan,
                expected_version=version,
                text="\nBo: check each claim against the source.",
            )
    if (actor, round_number) == ("Cy", 1):
        invitation = next(iter(_rows(view, "invitations")), None)
        if invitation is not None:
            return tool_call(
                "respond_invitation", target=invitation["channel"], accept=True
            )
    if (actor, round_number) == ("Cy", 2):
        group = _named(view, "channels", "/group")
        if group is not None:
            return tool_call(
                "send_message", target=group, text="Cy: I joined the group."
            )
    return None


def script(turn: FixtureTurn) -> list[ToolCall]:
    """Take the round's action in the first step, then end the turn."""
    call = proposal(turn) if turn.step == 0 else None
    return [] if call is None else [call]


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    async with fixture_transport(script) as transport:
        result = await run_application_async(
            make_request(), args.output.resolve(), transport=transport
        )
    print(json.dumps(result.status.model_dump(mode="json"), indent=2))
    return int(result.failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
