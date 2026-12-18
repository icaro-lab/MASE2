"""Run validated local action batches through the shared MASE application."""

import json
from dataclasses import dataclass
from pathlib import Path

from pydantic import JsonValue, ValidationError

from mase.application import RunResult, prepare_run_request, run_scripted
from mase.encoding import InvalidJSON, digest, parse_json
from mase.input_errors import InputError, InputReason
from mase.run_artifacts import read_private
from mase.schema_types import ParticipantId
from mase.schemas import (
    Action,
    ExecutionSpec,
    ParticipantMode,
    ParticipantSpec,
)
from mase.view.model import View

INPUT_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ScriptedPolicy:
    """Return one validated action batch for each declared logical round."""

    batches: tuple[tuple[Action, ...], ...]

    @property
    def policy_digest(self) -> str:
        return digest(
            {
                "schema_version": 1,
                "after_last_round": "idle",
                "batches": [
                    [action.model_dump(mode="json") for action in batch]
                    for batch in self.batches
                ],
            }
        )

    def decide(self, view: View) -> tuple[Action, ...]:
        if view.round >= len(self.batches):
            return ()
        return self.batches[view.round]

    def reset_context(self) -> None:
        return None


@dataclass(frozen=True, slots=True)
class ActionBatchInputs:
    """Bind one execution specification to one complete action-batch plan."""

    source_spec: ExecutionSpec
    spec: ExecutionSpec
    policies: dict[ParticipantId, ScriptedPolicy]

    def project_manifest(self) -> dict[str, JsonValue]:
        return {
            "kind": "mase_cli_action_batches",
            "schema_version": 2,
            "source_spec": self.source_spec.model_dump(mode="json"),
            "policies": {
                str(participant): {
                    "policy_digest": policy.policy_digest,
                    "batches": [
                        [action.model_dump(mode="json") for action in batch]
                        for batch in policy.batches
                    ],
                }
                for participant, policy in sorted(
                    self.policies.items(), key=lambda item: str(item[0])
                )
            },
        }


def _read_json(path: Path) -> JsonValue:
    raw = read_private(path, limit=INPUT_LIMIT)
    try:
        return parse_json(raw, max_bytes=INPUT_LIMIT)
    except InvalidJSON as error:
        raise InputError(InputReason.INVALID_JSON) from error


def read_execution_spec(path: Path) -> ExecutionSpec:
    """Read one bounded execution specification for CLI validation."""
    value = _read_json(path)
    try:
        return ExecutionSpec.model_validate_json(
            json.dumps(value, ensure_ascii=False, allow_nan=False)
        )
    except ValidationError as error:
        raise InputError(InputReason.INVALID_SPEC) from error


def bind_action_batches(spec: ExecutionSpec, path: Path) -> ActionBatchInputs:
    """Validate every participant batch and bind its stable policy identity."""
    raw = _read_json(path)
    if not isinstance(raw, dict) or set(raw) != {
        str(actor.participant_id) for actor in spec.participants
    }:
        raise InputError(InputReason.INVALID_POLICIES)
    policies: dict[ParticipantId, ScriptedPolicy] = {}
    participants: list[ParticipantSpec] = []
    for actor in spec.participants:
        rounds = raw[str(actor.participant_id)]
        if not isinstance(rounds, list) or len(rounds) > spec.rounds:
            raise InputError(InputReason.INVALID_POLICIES)
        batches: list[tuple[Action, ...]] = []
        for proposals in rounds:
            if not isinstance(proposals, list):
                raise InputError(InputReason.INVALID_POLICIES)
            if len(proposals) > spec.action_limit(actor.participant_id):
                raise InputError(InputReason.INVALID_POLICIES)
            try:
                actions = tuple(
                    Action.model_validate_json(
                        json.dumps(value, ensure_ascii=False, allow_nan=False)
                    )
                    for value in proposals
                )
            except ValidationError as error:
                raise InputError(InputReason.INVALID_POLICIES) from error
            if any(
                action.participant_id != actor.participant_id
                or action.execution_id != spec.execution_id
                for action in actions
            ):
                raise InputError(InputReason.POLICY_IDENTITY)
            batches.append(actions)
        policy = ScriptedPolicy(tuple(batches))
        if actor.mode != ParticipantMode.SCRIPTED:
            raise InputError(InputReason.PARTICIPANT_MODE)
        if (
            actor.policy_digest is not None
            and actor.policy_digest != policy.policy_digest
        ):
            raise InputError(InputReason.POLICY_DIGEST)
        policies[actor.participant_id] = policy
        participants.append(
            actor.model_copy(
                update={
                    "policy_id": "action-batches",
                    "policy_version": "1",
                    "policy_digest": policy.policy_digest,
                }
            )
        )
    return ActionBatchInputs(
        source_spec=spec,
        spec=ExecutionSpec.model_validate(
            spec.model_dump(mode="python") | {"participants": tuple(participants)}
        ),
        policies=policies,
    )


def run_action_batches(
    spec_path: Path,
    policies_path: Path,
    directory: Path,
) -> RunResult:
    """Run the bundled action-batch recipe through the shared application."""
    spec = read_execution_spec(spec_path)
    inputs = bind_action_batches(spec, policies_path)
    request = prepare_run_request(
        inputs.spec,
        project_path=Path(__file__).resolve().parent,
        project_id="mase.cli.action_batches",
        project_version="1",
        project_manifest=inputs.project_manifest(),
        scripted_policies=inputs.policies,
    )
    return run_scripted(request, directory)
