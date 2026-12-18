"""Run the phased vote with an offline fixture model."""

import argparse
import asyncio
import json
from pathlib import Path

from package import OPTIONS, make_request

from mase import JsonValue, run_application_async
from mase.testing import FixtureTurn, ToolCall, fixture_transport, tool_call


def _phase(view: dict[str, JsonValue]) -> str | None:
    records = view.get("records")
    for item in records if isinstance(records, list) else []:
        if isinstance(item, dict) and item.get("name") == "phase":
            value = item.get("value")
            return value if isinstance(value, str) else None
    return None


def _pair_channel(view: dict[str, JsonValue]) -> str | None:
    channels = view.get("channels")
    for item in channels if isinstance(channels, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name.startswith("pair"):
            return name
    return None


def script(turn: FixtureTurn) -> list[ToolCall]:
    """Send one message in the communicate phase and vote in the decide phase."""
    if turn.step:
        return []
    phase = _phase(turn.view)
    # This world shows round numbers, so `turn.round` is set.
    option = OPTIONS[
        (sum(map(ord, turn.participant)) + (turn.round or 0)) % len(OPTIONS)
    ]
    if phase == "communicate":
        channel = _pair_channel(turn.view)
        target = channel if channel is not None else "forum"
        return [tool_call("send_message", target=target, text=f"I lean to {option}.")]
    if phase == "decide" and "cast_vote" in turn.tools:
        ballot = f"ballot_{turn.participant}"
        return [
            tool_call(
                "cast_vote",
                target=ballot,
                expected_version=None,
                option=option,
            )
        ]
    return []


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
