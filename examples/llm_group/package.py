"""Use a Python script to supply replies for three participants."""

from datetime import date
from pathlib import Path
from uuid import uuid4

from mase import (
    Budget,
    ChannelFactory,
    DocumentFactory,
    ExecutionId,
    Model,
    PriceSchedule,
    Project,
    ResolvedTarget,
    RunRequest,
    ScopeSpec,
    experiment,
    model,
)

PROJECT = Project(path=Path(__file__).parent, id="llm-group", version="1")
INSTRUCTIONS = {
    "Ada": "Create plan.md with a short plan. Keep the text useful to the group.",
    "Bo": "Create an invite-only group channel for Cy. Edit plan.md with one short addition.",
    "Cy": "Accept Bo's invitation to the group channel. Send one short message after you join.",
}
FIXTURE_MODEL = Model(
    target=ResolvedTarget(
        max_input_tokens=32_000,
        max_output_tokens=512,
        max_request_bytes=256_000,
        max_response_bytes=64_000,
        timeout_seconds=30,
    ),
    price=PriceSchedule(
        version="synthetic-example",
        source_date=date(2026, 9, 1),
        input_nanodollars_per_million_tokens=1_000_000_000,
        cache_read_nanodollars_per_million_tokens=100_000_000,
        cache_write_nanodollars_per_million_tokens=1_000_000_000,
        output_nanodollars_per_million_tokens=4_000_000_000,
    ),
    source="fixture",
)
BUDGET = Budget(
    max_calls=8,
    max_input_tokens=128_000,
    max_output_tokens=4_096,
    max_cost_nanodollars=10_000_000_000,
)


def make_request() -> RunRequest:
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=tuple(
            model(name, text, model=FIXTURE_MODEL, budget=BUDGET)
            for name, text in INSTRUCTIONS.items()
        ),
        rounds=3,
        memory_rounds=5,
        scopes=(
            ScopeSpec(
                scope_id="shared",
                max_created_documents=1,
                max_document_bytes=4096,
                max_live_channels=1,
                max_created_channels=1,
                max_messages=3,
                max_recipient_deliveries=6,
                max_retained_message_bytes=4096,
            ),
        ),
        factories=(
            DocumentFactory(
                factory_id="documents",
                name="documents",
                scope_id="shared",
                access={"create": ("Ada",)},
                allowed_types=("text/markdown",),
                max_per_creator=1,
                max_bytes=4096,
                created_ceiling={"read": ("Bo", "Cy"), "write": ("Bo",)},
            ),
            ChannelFactory(
                factory_id="channels",
                name="channels",
                scope_id="shared",
                access={"create": ("Bo",)},
                allowed_members=("Bo", "Cy"),
                max_members=2,
                max_lifetime_rounds=2,
            ),
        ),
    )
