"""Preserve execution time and callback state across runner invocations."""

from collections.abc import Callable, Mapping
from pathlib import Path
from time import monotonic, time
from typing import Literal
from uuid import UUID

from mase.async_runner import MixedPolicy, resume_async, run_async
from mase.checkpoint_types import (
    CHECKPOINT_TIME_TOLERANCE_SECONDS,
    Checkpointable,
    PolicyCheckpoint,
    ResumeUnavailable,
    RunnerCheckpoint,
    callback_state,
    participant_state_digest,
)
from mase.checkpoints import read_checkpoint, save_checkpoint, save_policy
from mase.completion import CompletionPolicy
from mase.encoding import canonical_bytes, parse_json
from mase.engine import Engine
from mase.engine_state import SqliteState
from mase.lifecycle import StopReason
from mase.provider import ProviderJournal
from mase.run_artifacts import replace_private
from mase.run_settings import RunSettings
from mase.runner import WallLimitExceeded
from mase.schemas import DispatchId, ExecutionStatus, ParticipantId
from mase.state_serialization import read_metadata, stored_object, write_metadata
from mase.storage import Store


class ResumeSession:
    """Own checkpoints while the common scheduler owns rounds and turns."""

    def __init__(
        self,
        engine: Engine,
        store: Store,
        policies: Mapping[ParticipantId, MixedPolicy],
        *,
        journal: ProviderJournal,
        epoch: int,
        manifest_digest: str,
        directory: Path,
        completion: CompletionPolicy | None = None,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        self.engine, self.store, self.journal = engine, store, journal
        self.policies = dict(policies)
        self.epoch, self.manifest_digest = epoch, manifest_digest
        self.directory, self.completion = directory, completion
        self.clock, self.wall_clock = clock or monotonic, wall_clock or time
        self.remaining = float(engine.shared_spec.limits.wall_limit_seconds)
        self.deadline = self.clock() + self.remaining
        self.cursor: Literal["round", "advance", "finish"] = "round"
        self.completion_reason: str | None = None
        # The round in which `cursor` was set. The cursor describes only that
        # round; see `checkpoint`.
        self.cursor_round = engine.round
        # Whether the allowance ended while no process ran the execution.
        self.expired = False

    def initialize(self) -> None:
        self.checkpoint("running")

    def restore(self) -> None:
        saved = read_checkpoint(self.store)
        spec = self.engine.shared_spec
        self._check_history()
        if (
            saved.execution_id != spec.execution_id
            or saved.manifest_digest != self.manifest_digest
        ):
            raise ResumeUnavailable("Checkpoint belongs to another run")
        if (
            saved.epoch >= self.epoch
            or self.engine.status is not ExecutionStatus.RUNNING
        ):
            raise ResumeUnavailable("Checkpoint owner or execution status is invalid")
        if saved.end_round != spec.rounds or self.engine.round not in {
            saved.round,
            saved.round + int(saved.cursor == "advance"),
        }:
            raise ResumeUnavailable("Checkpoint differs from the current round")
        self.remaining = saved.remaining_seconds
        if saved.active_since is not None:
            elapsed = self.wall_clock() - saved.active_since
            if elapsed < 0:
                raise ResumeUnavailable(
                    "Wall clock moved backward after the checkpoint"
                )
            self.remaining -= elapsed
        if self.remaining <= 0:
            # The wall limit passed after the last checkpoint. No round can
            # run, so `run` ends the execution as at its wall limit and the
            # retained rounds reach the evidence.
            self.remaining, self.deadline = 0.0, self.clock()
            self.expired = True
            return
        self.deadline = self.clock() + self.remaining
        self.cursor, self.completion_reason = saved.cursor, saved.completion_reason
        self.cursor_round = saved.round
        restored: list[tuple[Checkpointable, PolicyCheckpoint]] = []
        with self.store.transaction() as connection:
            for participant, policy in self.policies.items():
                raw = read_metadata(connection, f"policy_checkpoint:{participant}")
                event = connection.execute(
                    "SELECT payload FROM events WHERE kind='policy.checkpoint' "
                    "AND json_extract(payload,'$.participant_id')=? ORDER BY sequence DESC LIMIT 1",
                    (str(participant),),
                ).fetchone()
                if (
                    event is None
                    or stored_object(parse_json(event[0]))["checkpoint"] != raw
                ):
                    raise ResumeUnavailable("Policy checkpoint differs from its event")
                if not isinstance(policy, Checkpointable):
                    raise ResumeUnavailable("Policy cannot restore its retained state")
                restored.append(
                    (policy, PolicyCheckpoint.model_validate_json(canonical_bytes(raw)))
                )
        for policy, checkpoint in restored:
            policy.restore_checkpoint(checkpoint)
        if self.completion is not None:
            if (
                not isinstance(self.completion, Checkpointable)
                or saved.completion_state is None
            ):
                raise ResumeUnavailable("Completion rule cannot restore its state")
            self.completion.restore_checkpoint(saved.completion_state)
        if self.cursor == "advance" and self.engine.round == saved.round:
            self.engine.advance_round()
            self.cursor = "round"

    def _check_history(self) -> None:
        spec = self.engine.shared_spec
        remaining = float(spec.limits.wall_limit_seconds)
        epoch = accounting = 0
        with self.store.transaction() as connection:
            for row in connection.execute(
                "SELECT sequence,payload FROM events WHERE kind='execution.checkpoint' ORDER BY sequence"
            ):
                checkpoint = RunnerCheckpoint.model_validate_json(row["payload"])
                if (
                    checkpoint.execution_id != spec.execution_id
                    or checkpoint.manifest_digest != self.manifest_digest
                    or checkpoint.end_round != spec.rounds
                ):
                    raise ResumeUnavailable(
                        "Checkpoint history has inconsistent identity"
                    )
                if (
                    checkpoint.epoch < epoch
                    or checkpoint.epoch >= self.epoch
                    or checkpoint.remaining_seconds
                    > remaining + CHECKPOINT_TIME_TOLERANCE_SECONDS
                    or checkpoint.accounting_sequence < accounting
                ):
                    raise ResumeUnavailable(
                        "Checkpoint history regresses or refunds time"
                    )
                if checkpoint.world_sequence != row["sequence"] - 1:
                    raise ResumeUnavailable("Checkpoint has another world frontier")
                for table, sequence, identity in (
                    ("events", checkpoint.world_sequence, checkpoint.world_hash),
                    (
                        "accounting_events",
                        checkpoint.accounting_sequence,
                        checkpoint.accounting_hash,
                    ),
                ):
                    found = connection.execute(
                        f"SELECT event_hash FROM {table} WHERE sequence=?", (sequence,)
                    ).fetchone()
                    expected = (
                        "0" * 64
                        if sequence == 0
                        else None
                        if found is None
                        else found[0]
                    )
                    if expected != identity:
                        raise ResumeUnavailable("Checkpoint frontier is unavailable")
                epoch, accounting = checkpoint.epoch, checkpoint.accounting_sequence
                remaining = min(remaining, checkpoint.remaining_seconds)

    def checkpoint(
        self, reason: Literal["running", "paused", "suspended", "blocked"]
    ) -> RunnerCheckpoint:
        states = {
            str(key): callback_state(policy, required=True)
            for key, policy in self.policies.items()
        }
        completion_state = (
            None
            if self.completion is None
            else callback_state(self.completion, required=True)
        )
        wall_stamp = self.wall_clock()
        self.remaining = min(self.remaining, max(0.0, self.deadline - self.clock()))
        current_round = self.engine.round
        if current_round != self.cursor_round:
            # The run advanced after the cursor was set, so the current round
            # has not ended. A pause, a 402 suspension, or an interrupt in
            # this round resumes the round itself.
            self.cursor, self.completion_reason = "round", None
            self.cursor_round = current_round
        spec = self.engine.shared_spec
        with self.store.transaction() as connection:
            for participant, state in states.items():
                assert state is not None
                save_policy(connection, participant, state)
            world = connection.execute(
                "SELECT sequence,event_hash FROM events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            account = connection.execute(
                "SELECT sequence,event_hash FROM accounting_events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            # Indexed reads: the cost does not grow with finished requests.
            blocked = tuple(
                DispatchId(UUID(row[0]))
                for row in connection.execute(
                    "SELECT dispatch_id FROM provider_dispatches "
                    "WHERE state IN ('unknown', 'dispatched') ORDER BY rowid"
                )
            )
            unresolved = tuple(
                DispatchId(UUID(row[0]))
                for row in connection.execute(
                    "SELECT dispatch_id FROM provider_dispatches "
                    "WHERE unresolved = 1 ORDER BY rowid"
                )
            )
            checkpoint = RunnerCheckpoint(
                execution_id=spec.execution_id,
                manifest_digest=self.manifest_digest,
                epoch=self.epoch,
                round=current_round,
                end_round=spec.rounds,
                cursor=self.cursor,
                completion_reason=self.completion_reason,
                remaining_seconds=self.remaining,
                active_since=wall_stamp if reason == "running" else None,
                reason="blocked" if blocked and reason != "running" else reason,
                world_sequence=world[0],
                world_hash=world[1],
                accounting_sequence=0 if account is None else account[0],
                accounting_hash="0" * 64 if account is None else account[1],
                blocked_dispatches=blocked,
                unresolved_accounting=unresolved,
                controls_digest=participant_state_digest(
                    SqliteState(connection).participants()
                ),
                completion_state=completion_state,
            )
            save_checkpoint(connection, checkpoint)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        replace_private(
            self.directory / "checkpoint.json",
            canonical_bytes(checkpoint.model_dump(mode="json")),
        )
        return checkpoint

    def progress(
        self, cursor: Literal["round", "advance", "finish"], reason: str | None
    ) -> None:
        self.cursor, self.completion_reason = cursor, reason
        self.cursor_round = self.engine.round
        self.checkpoint("running")

    def pause_requested(self) -> bool:
        with self.store.transaction() as connection:
            requested = read_metadata(connection, "pause_requested", required=False)
            if requested is True:
                write_metadata(connection, "pause_requested", False)
                return True
        return False

    async def run(
        self,
        *,
        resume: bool,
        settings: RunSettings,
        pause_after_round: int | None,
        pause_when: Callable[[int], bool] | None = None,
        unknown_on_resume: Literal["block", "skip"],
        timings: dict[str, float] | None = None,
    ) -> str | None:
        def should_pause() -> bool:
            return self.pause_requested() or (
                pause_when is not None and pause_when(self.engine.round)
            )

        if self.expired:
            self.journal.recover()
            self.engine.stop(StopReason.WALL_LIMIT)
            raise WallLimitExceeded("Execution allowance was exhausted before recovery")
        if self.cursor == "finish":
            self.engine.stop(self.completion_reason or "completed")
            return self.engine.freeze()
        if resume:
            result = await resume_async(
                self.engine,
                self.journal,
                self.policies,
                completion=self.completion,
                settings=settings,
                pause_after_round=pause_after_round,
                unknown_on_resume=unknown_on_resume,
                clock=self.clock,
                deadline=self.deadline,
                progress=self.progress,
                preserve_interruption=True,
                pause_requested=should_pause,
                timings=timings,
            )
        else:
            result = await run_async(
                self.engine,
                self.policies,
                journal=self.journal,
                completion=self.completion,
                settings=settings,
                pause_after_round=pause_after_round,
                clock=self.clock,
                deadline=self.deadline,
                progress=self.progress,
                preserve_interruption=True,
                pause_requested=should_pause,
                timings=timings,
            )
        if result is None:
            self.checkpoint("paused")
        return result
