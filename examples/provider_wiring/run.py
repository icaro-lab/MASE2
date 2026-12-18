"""Run the neutral example with a fixture or an explicitly configured OpenRouter endpoint."""

import argparse
import asyncio
import os
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import get_args

from package import WiringPackage, make_package

from mase import (
    LivePolicyDefinition,
    OpenRouterTransport,
    PriceSchedule,
    StatelessPolicy,
    resolve_openrouter,
    resume_application_async,
    run_application_async,
)
from mase.encoding import canonical_bytes
from mase.openrouter import DEFAULT_REQUEST_TIMEOUT, MAX_CATALOG_BYTES
from mase.provider_types import DEFAULT_REASONING_EFFORT, ReasoningEffort
from mase.run_artifacts import read_private
from mase.run_manifest import MAX_RUN_MANIFEST_BYTES, RunManifest
from mase.testing import FixtureTurn, ToolCall, fixture_transport, tool_call


def fixture(turn: FixtureTurn) -> list[ToolCall]:
    """Write the signal once in the offline example."""
    if turn.round == 0 and not turn.step and "set_record" in turn.tools:
        return [
            tool_call(
                "set_record", target="signal", value="wiring-ok", expected_version=0
            )
        ]
    return []


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--pause-after-round", type=int)
    parser.add_argument(
        "--provider", choices=("fixture", "openrouter"), default="fixture"
    )
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--model")
    parser.add_argument(
        "--reasoning-effort", choices=get_args(ReasoningEffort.__value__)
    )
    parser.add_argument("--backend")
    parser.add_argument(
        "--max-input-tokens",
        type=int,
        help="Input cap for each request; at most the endpoint context length.",
    )
    parser.add_argument("--max-output-tokens", type=int)
    parser.add_argument("--max-cost-nanodollars", type=int)
    parser.add_argument(
        "--wall-limit-seconds", type=int, help="Execution-loop allowance across rounds."
    )
    parser.add_argument(
        "--request-timeout-seconds", type=int, help="Timeout for each provider request."
    )
    parser.add_argument("--allow-network", action="store_true")
    args = parser.parse_args()
    if args.resume:
        if any(
            value is not None
            for value in (
                args.model,
                args.backend,
                args.catalog,
                args.max_input_tokens,
                args.max_output_tokens,
                args.max_cost_nanodollars,
                args.reasoning_effort,
                args.wall_limit_seconds,
                args.request_timeout_seconds,
            )
        ):
            parser.error("Resume uses the retained provider settings")
        manifest = RunManifest.model_validate_json(
            read_private(args.output / "run.json", limit=MAX_RUN_MANIFEST_BYTES)
        )
        if manifest.project.id != "provider-wiring":
            raise ValueError("Run is not a provider wiring example")
        definition = LivePolicyDefinition.model_validate_json(
            canonical_bytes(manifest.project.manifest["definition"])
        )
        package = WiringPackage(manifest.spec, definition)
    elif args.provider == "openrouter":
        if (
            args.catalog is None
            or args.model is None
            or args.backend is None
            or args.max_cost_nanodollars is None
        ):
            parser.error(
                "OpenRouter requires --catalog, --model, --backend, and --max-cost-nanodollars"
            )
        profile = resolve_openrouter(
            read_private(args.catalog, limit=MAX_CATALOG_BYTES),
            model=args.model,
            backend=args.backend,
            source_date=date.today(),
            max_output_tokens=1024
            if args.max_output_tokens is None
            else args.max_output_tokens,
            max_input_tokens=args.max_input_tokens,
            reasoning_effort=args.reasoning_effort or DEFAULT_REASONING_EFFORT,
            timeout_seconds=DEFAULT_REQUEST_TIMEOUT
            if args.request_timeout_seconds is None
            else args.request_timeout_seconds,
        )
        package = make_package(
            source="network",
            price=profile.price,
            target=profile.target,
            max_cost_nanodollars=args.max_cost_nanodollars,
            rounds=2,
            wall_limit_seconds=args.wall_limit_seconds,
        )
    else:
        if any(
            value is not None
            for value in (args.catalog, args.model, args.backend, args.reasoning_effort)
        ):
            parser.error(
                "Selecting a model or endpoint requires --provider openrouter."
            )
        price = PriceSchedule(
            version="synthetic",
            source_date=date(2026, 1, 1),
            input_nanodollars_per_million_tokens=1_000_000,
            cache_read_nanodollars_per_million_tokens=1_000_000,
            cache_write_nanodollars_per_million_tokens=1_000_000,
            output_nanodollars_per_million_tokens=1_000_000,
        )
        package = make_package(
            source="fixture",
            price=price,
            **{
                name: value
                for name, value in vars(args).items()
                if name
                in {"max_input_tokens", "max_output_tokens", "max_cost_nanodollars"}
                and value is not None
            },
            rounds=2,
            wall_limit_seconds=args.wall_limit_seconds,
            request_timeout_seconds=args.request_timeout_seconds,
        )
    request = replace(
        package.application_request,
        resumable=True,
        keep_state=True,
        scripted_policies={
            participant: StatelessPolicy(policy)
            for participant, policy in package.peer_policies.items()
        },
    )
    network = package.definition.account.source == "network"
    if network:
        if not args.allow_network:
            parser.error("Network execution requires --allow-network")
        credential = os.environ.get("OPENROUTER_API_KEY")
        if not credential:
            parser.error("Set OPENROUTER_API_KEY in the caller environment")
        transport = OpenRouterTransport(credential)
    else:
        transport = fixture_transport(fixture)
    async with transport:
        run = resume_application_async if args.resume else run_application_async
        result = await run(
            request,
            args.output,
            transport=transport,
            allow_network=args.allow_network,
            pause_after_round=args.pause_after_round,
        )
    print(result.status.model_dump_json(indent=2))
    return int(result.failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
