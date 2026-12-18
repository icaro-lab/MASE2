"""Run three cycles of private voting.

Each pair of voters shares a channel for one cycle. The clerk announces
each phase one round in advance. A scripted participant counts the votes
and a publisher gives each voter the result of the previous cycle.
"""

from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from mase import (
    AccessChange,
    Action,
    ActionContext,
    ActionRejected,
    Budget,
    ChannelSpec,
    CustomAction,
    ExecutionId,
    JsonValue,
    Model,
    ParticipationChange,
    PriceSchedule,
    Project,
    RecordSpec,
    ResolvedTarget,
    RunRequest,
    StatelessPolicy,
    View,
    WriteCheck,
    experiment,
    model,
    scripted,
)
from mase.schema_types import WireModel

PROJECT = Project(path=Path(__file__).parent, id="phased-votes", version="1")
VOTERS = tuple(f"voter{index}" for index in range(8))
CYCLES = 3
PHASES = ("prepare", "communicate", "decide", "count")
OPTIONS: tuple[str, ...] = ("A", "B", "C")
INSTRUCTIONS = (
    "You take part in a group decision among options A, B, and C. The record "
    "`phase` names the current phase. In the communicate phase, send one short "
    "message: to your private channel when you have one, otherwise to the forum. "
    "In the decide phase, cast one vote with `cast_vote`. Your private record "
    "`feedback_<your name>` reports the result of the previous cycle."
)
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
        source_date=date(2026, 10, 1),
        input_nanodollars_per_million_tokens=1_000_000_000,
        cache_read_nanodollars_per_million_tokens=100_000_000,
        cache_write_nanodollars_per_million_tokens=1_000_000_000,
        output_nanodollars_per_million_tokens=4_000_000_000,
    ),
    source="fixture",
)
BUDGET = Budget(
    max_calls=40,
    max_input_tokens=1_000_000,
    max_output_tokens=20_000,
    max_cost_nanodollars=10**12,
)


def phase_of(round_number: int) -> str:
    return PHASES[round_number % len(PHASES)]


def pairs(cycle: int) -> tuple[tuple[str, str], ...]:
    """Pair the voters for one cycle by rotation, so partners change."""
    shift = cycle % (len(VOTERS) - 1) + 1
    order = list(VOTERS)
    pinned, rest = order[0], order[1:]
    rest = rest[shift - 1 :] + rest[: shift - 1]
    circle = [pinned, *rest]
    half = len(circle) // 2
    return tuple((circle[index], circle[-1 - index]) for index in range(half))


class VoteArguments(WireModel):
    option: Literal["A", "B", "C"]


def cast_vote(
    context: ActionContext,
    value: JsonValue,
    arguments: BaseModel,
    reads: Mapping[str, JsonValue],
) -> JsonValue:
    """Record the actor's vote for the current cycle while the vote is open."""
    del value
    if reads["phase"] != "decide":
        raise ActionRejected("vote_closed", "Votes are open only in the decide phase.")
    vote = VoteArguments.model_validate(arguments)
    return {"cycle": context.round // len(PHASES), "option": vote.option}


CAST_VOTE = CustomAction(
    name="cast_vote",
    version="1",
    apply=cast_vote,
    description="Cast your vote for this cycle. Votes are open in the decide phase.",
    arguments=VoteArguments,
    reads=("phase",),
)


class Clerk:
    """Announce each phase one round ahead.

    The clerk writes `phase` in the round before it applies. It writes nothing
    in a decide round: votes commit in that round's batch, and `cast_vote`
    reads `phase` at commit, so a write in the same batch could close the vote
    before some votes commit.
    """

    def decide(self, view: View) -> tuple[Action, ...]:
        upcoming = phase_of(view.round + 1)
        if phase_of(view.round) == "decide" or view.round + 1 >= CYCLES * len(PHASES):
            return ()
        return (view.act("set_record", "phase", value=upcoming),)


class Tally:
    """Count the votes for the current cycle."""

    def decide(self, view: View) -> tuple[Action, ...]:
        cycle = view.round // len(PHASES)
        counts = dict.fromkeys(OPTIONS, 0)
        votes: dict[str, JsonValue] = {}
        for voter in VOTERS:
            ballot = view.record(f"ballot_{voter}")
            value = None if ballot is None else ballot.value
            if isinstance(value, dict) and value.get("cycle") == cycle:
                option = str(value["option"])
                counts[option] += 1
                votes[voter] = option
        winner = max(OPTIONS, key=lambda option: (counts[option], option))
        result: dict[str, JsonValue] = {
            "cycle": cycle,
            "counts": dict[str, JsonValue](counts),
            "winner": winner,
            "votes": votes,
        }
        return (view.act("set_record", "tally", value=result),)


class Publisher:
    """Write one voter's private feedback from the latest tally."""

    def __init__(self, voter: str) -> None:
        self.voter = voter

    def decide(self, view: View) -> tuple[Action, ...]:
        tally = view.record("tally")
        value = None if tally is None else tally.value
        if not isinstance(value, dict) or "winner" not in value:
            return ()
        votes = value.get("votes")
        own = votes.get(self.voter) if isinstance(votes, dict) else None
        feedback = {
            "cycle": value["cycle"],
            "your_vote": own,
            "winner": value["winner"],
            "you_matched": own == value["winner"],
        }
        return (view.act("set_record", f"feedback_{self.voter}", value=feedback),)


def _schedule() -> list[AccessChange | ParticipationChange]:
    """Return the cycle schedule with group and pair targets."""
    changes: list[AccessChange | ParticipationChange] = []
    pair_channels = tuple(f"pair{index}" for index in range(len(VOTERS) // 2))
    for cycle in range(CYCLES):
        base = cycle * len(PHASES)
        communicate, decide, count = base + 1, base + 2, base + 3
        if base:
            changes += [
                ParticipationChange(
                    at_round=base, participant="@publishers", active=True
                ),
                ParticipationChange(at_round=base, participant="Tally", active=False),
            ]
        changes += [
            ParticipationChange(
                at_round=communicate, participant="@voters", active=True
            ),
            ParticipationChange(
                at_round=communicate, participant="@publishers", active=False
            ),
            AccessChange(
                at_round=communicate,
                participant="@voters",
                resource_id="forum",
                rights=("write",),
                active=True,
            ),
        ]
        changes += [
            AccessChange(
                at_round=communicate,
                participant=pair,
                resource_id=channel,
                rights=("read", "write"),
                active=True,
            )
            for channel, pair in zip(pair_channels, pairs(cycle), strict=True)
        ]
        changes += [
            AccessChange(
                at_round=decide,
                participant="@voters",
                resource_id="forum",
                rights=("write",),
                active=False,
            ),
            *(
                AccessChange(
                    at_round=decide,
                    participant=pair,
                    resource_id=channel,
                    rights=("write",),
                    active=False,
                )
                for channel, pair in zip(pair_channels, pairs(cycle), strict=True)
            ),
            ParticipationChange(at_round=count, participant="@voters", active=False),
            ParticipationChange(at_round=count, participant="Tally", active=True),
            *(
                AccessChange(
                    at_round=count,
                    participant=pair,
                    resource_id=channel,
                    rights=("read",),
                    active=False,
                )
                for channel, pair in zip(pair_channels, pairs(cycle), strict=True)
            ),
        ]
    return changes


def make_request() -> RunRequest:
    publishers = tuple(f"publisher_{voter}" for voter in VOTERS)
    return experiment(
        ExecutionId(uuid4()),
        project=PROJECT,
        participants=(
            *(
                model(
                    voter,
                    INSTRUCTIONS,
                    model=FIXTURE_MODEL,
                    budget=BUDGET,
                    active=False,
                    max_actions_per_round=1,
                )
                for voter in VOTERS
            ),
            scripted("Clerk", StatelessPolicy(Clerk())),
            scripted("Tally", StatelessPolicy(Tally()), active=False),
            *(
                scripted(name, StatelessPolicy(Publisher(voter)))
                for name, voter in zip(publishers, VOTERS, strict=True)
            ),
        ),
        rounds=CYCLES * len(PHASES),
        groups={"voters": VOTERS, "publishers": publishers},
        records=(
            RecordSpec(
                record_id="phase",
                value="prepare",
                access={"read": ("@voters", "Clerk"), "write": ("Clerk",)},
            ),
            RecordSpec(
                record_id="tally",
                value={},
                access={"read": ("@publishers", "Tally"), "write": ("Tally",)},
            ),
            *(
                RecordSpec(
                    record_id=f"ballot_{voter}",
                    value=None,
                    access={"read": ("Tally",), "cast_vote": (voter,)},
                    write_check=WriteCheck.NONE,
                )
                for voter in VOTERS
            ),
            *(
                RecordSpec(
                    record_id=f"feedback_{voter}",
                    value={},
                    access={
                        "read": (voter, f"publisher_{voter}"),
                        "write": (f"publisher_{voter}",),
                    },
                )
                for voter in VOTERS
            ),
        ),
        channels=(
            # Only voters need to receive forum messages.
            ChannelSpec(
                channel_id="forum",
                access={"read": ("@voters",)},
                ceiling={"read": ("@voters",), "write": ("@voters",)},
            ),
            *(
                ChannelSpec(
                    channel_id=f"pair{index}",
                    ceiling={"read": ("@voters",), "write": ("@voters",)},
                )
                for index in range(len(VOTERS) // 2)
            ),
        ),
        interventions=_schedule(),
        custom_actions=(CAST_VOTE,),
        memory_rounds=0,
    )
