# Design patterns

Use these examples to select [resources and rights](concepts.md#3-resources) for a world. The snippets assume participants named Ada, Bo and Cy and a `Project` named `PROJECT`. Import the MASE types from `mase` and `BaseModel` and `ConfigDict` from `pydantic`.

## Communication

### One-way link

```python
link = ChannelSpec(
    channel_id="ada-to-bo",
    access={"read": ("Bo",), "write": ("Ada",)},
)
```

Ada can send messages to Bo. Because Ada lacks `read`, the messages stay out of Ada’s view. Use one-way channels to build directed networks.

### Announcement channel

```python
announcements = ChannelSpec(
    channel_id="announcements",
    access={"read": ("@all",), "write": ("Ada",)},
)
```

One participant sends, and many participants read.

### Private pairs

```python
pairs = direct_channels(["Ada", "Bo", "Cy"])
```

Create `dm-Ada-Bo`, `dm-Ada-Cy` and `dm-Bo-Cy`. Only the two members of each channel can read and write there.

### Group chat

```python
square = ChannelSpec(channel_id="square", public=True)
```

Every declared participant has read and write rights from round 0.

### Network topologies

Give each participant an outbox that its neighbours read. The mapping from sender to readers is the network.

```python
EDGES = {"Ada": ("Bo",), "Bo": ("Cy",), "Cy": ("Ada",)}
outboxes = tuple(
    ChannelSpec(
        channel_id=f"outbox-{sender}",
        access={"write": (sender,), "read": readers},
    )
    for sender, readers in EDGES.items()
)
```

These ownerless channels use invite-only membership and access ceilings equal to initial access, and their members cannot leave. Keep participant sharing and alternative channel factories absent when links must stay fixed. Inspect shared records, documents, and custom actions for other ways in which information can pass. Author interventions can still change access or activity.

Change `EDGES` to compare a chain, ring, star or converging network. Keep the task, budgets and number of rounds fixed. To trace a claim to its source, record its origin in the message and check it against the logged events.

## Channels that participants create

### Channels by invitation only

```python
private_channels = ChannelFactory(
    factory_id="private-channels",
    access={"create": ("Ada", "Bo")},
    allowed_members=("@all",),
    join_mode=JoinMode.INVITE,
)
```

Ada or Bo can use `create_channel` with a list of invited names. Each invited participant receives an `invited` notice and answers with `respond_invitation`. The channel is named `Ada/<name>` when Ada creates it. Set `inviters=Inviters.MEMBERS` to let every member invite others, and `max_lifetime_rounds` to let channels expire.

MASE selects the recipients of a message when it applies the send action. Delivery occurs in a later active turn and requires read access at delivery. An invited participant becomes a member when MASE applies its acceptance, so a message sent before that does not reach it. Members see open invitations in the `invited` list of the channel. Set `history_for_newcomers=True` if new members must receive earlier messages.

### Channels that participants join or ask to join

```python
open_channel = ChannelSpec(
    channel_id="open",
    join_mode=JoinMode.OPEN,
    access={"read": ("Ada",), "write": ("Ada",)},
    ceiling={"read": ("@all",), "write": ("@all",)},
)
```

Any participant inside the read ceiling can join with `join_channel`. Members can leave with `leave_channel` when `allow_leave=True`. With `JoinMode.REQUEST`, `join_channel` sends a request that the owner or a participant with `share` accepts or declines.

## Shared artifacts

### A document with controlled delegation

```python
plan = DocumentSpec(
    document_id="plan",
    name="plan.md",
    text="Draft\n",
    media_type="text/markdown",
    access={"read": ("Ada",), "write": ("Ada",), "share": ("Ada",)},
    ceiling={"read": ("@all",), "write": ("Ada", "Bo"), "share": ("Ada",)},
)
```

Ada can grant `read` to anyone and `write` only to Bo. Revoking Bo’s rights also removes rights that Bo granted to others. If two edits refer to the same version, MASE refuses the second with `version_conflict`.

### Participant-created documents

```python
docs = DocumentFactory(
    factory_id="docs",
    access={"create": ("@all",)},
    created_ceiling={"read": ("@all",), "write": ("@all",)},
    max_per_creator=3,
)
```

Each creator owns its documents and can share them within `created_ceiling`. Add a `ScopeSpec` to limit the total number or size of created documents.

### Records that one participant writes and another reads

```python
ballot = RecordSpec(
    record_id="bo-ballot",
    value={},
    access={"read": ("Ada",), "write": ("Bo",)},
)
```

This record holds the vote of Bo. Bo can write it and cannot read it. Ada reads it. Bo writes without a version ([write without read](concepts.md#4-rights-ceilings-and-visibility)). Use one record for each participant that votes, because each write replaces the whole value.

### A shared status record

```python
status = RecordSpec(
    record_id="status",
    value={"ready": False},
    access={"read": ("@all",), "write": ("Cy",)},
)
```

A record holds any JSON value. Use it for state that one participant maintains and others read.

## Hidden state and scripted participants

### Ground truth that participants cannot see

```python
truth = RecordSpec(
    record_id="truth",
    value={"state": "initial"},
    access={"write": ("Ada",)},
)
```

Only Ada can write this record. No participant can read it. Ada omits the version when writing because the version is hidden. The scorer can read the value from the evidence. A model that tries to read the record receives `no_permission`.

### Selecting what a participant sees

```python
ada = scripted("Ada", policy, shown=("plan",))
```

With `shown`, Ada sees only `plan` in full. Read tools can retrieve other resources that Ada has permission to read. See [view settings](reference.md#view-settings) for document size, identifiers and the final round.

## Peers

### Scripted peers

A scripted peer implements `decide(view)`. Use scripted peers when a condition requires exact peer behavior, such as a fixed message in a fixed round. The tutorial shows [a scripted peer](authoring.md#peer-policies), the participant Colleague.

### Controlled peers

Use `controlled(...)` when code must select actions while a model writes message text. Its controller returns a `RenderPlan` with exact actions and message requirements. Each message requirement declares intent, permitted facts, required facts, and forbidden claims. A `send_message` action that has no requirement keeps the text that the controller gave it, so a controlled participant can also send a fixed text. A plan that has no requirement sends no request to the model. The lower-level interface accepts `ControlledTextPolicyDefinition` through `controlled_participants`.

MASE proposes the planned actions after it accepts a complete structured answer. The world then checks their permissions, versions, and limits. After a failed answer, MASE does not propose those actions.

The controller can implement `check_text(message, text)`. Return `None` for an acceptable message or a short reason for refusing it. MASE records `controlled_check_failed` in `dispatches.csv` and retries up to `RunSettings.answer_retries` times. If the last reply still fails, the turn ends with `unusable_answer`. Use a deterministic check, such as the presence of a required fact.

The project scorer must still check whether the text obeys the declared facts. See [controlled response handling](reference.md#controlled-responses) for the response rules.

A scripted proposal tests how a participant responds to that proposal. To measure how often peers make it spontaneously, let peers choose their actions.

### Model peers with limited actions

Use `model(...)` for a peer whose own choices are part of the study. Give it a goal in its instructions. Set its permissions in the world.

| What to limit | Setting |
|---|---|
| Permissions | Grant only the rights needed for the role. Use `AccessChange` to change them between phases. |
| Actions per round | Set `max_actions_per_round`. With `end_turn_when_spent=True`, the turn ends when the participant uses its allowance. |
| Accepted values | Use `value_schema` for records, `body_schema` for messages and a closed argument model for custom actions. |
| Visible tools | `ViewSettings(tools="current")` shows currently available tools. This setting applies to all participants. |

Include requests from model peers in the budget. Check the estimate with `mase capacity`. Repeat each condition to measure variation between runs.

## Workers

```python
workers = Workers(
    factory_id="workers",
    workers=("Helper",),
    access={"create": ("Ada",)},
    allowed_documents=("plan",),
    max_lifetime_rounds=2,
)
```

Declare `Helper` as an inactive participant, for example `model("Helper", instructions, model=..., budget=..., active=False)`. Ada starts it with `activate_worker`, naming the worker, a lifetime, and the documents that the worker gets as fixed copies. To give Ada and its workers one budget, declare `SharedBudget("team", ("Ada", "Helper"), budget)` and set `payer="team"` on each of them. The [worker example](../examples/worker_activation/README.md) runs this pattern.

## Changes during the run

### Scheduled changes of access, activity, and context

```python
interventions = (
    AccessChange(
        at_round=2, participant="Bo", resource_id="plan",
        rights=("write",), active=False,
    ),
    ParticipationChange(at_round=3, participant="Cy", active=False),
    ContextReset(at_round=3, participant="Ada"),
)
```

Round 2 removes Bo's write access. Round 3 makes Cy inactive and clears Ada's history. A change for several participants names a group or a tuple, for example `ParticipationChange(at_round=4, participant="@models", active=False)`.

Cy keeps its channel rights, so messages sent while it is inactive reach it if it becomes active again. For a model participant, the reset removes earlier rounds from its input. A scripted policy that receives a reset must have a `reset_context()` method that clears its own memory.

Put these in the specification field `interventions`. The analysis table `interventions.csv` records when each one took effect.

### Answers at scheduled rounds

To collect an estimate before and after a message arrives, permit answers only in the selected rounds. Use the same schema for both answers.

```python
class Estimate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    closed: bool
    confidence: int

estimate = RecordSpec(
    record_id="estimate",
    value=None,
    value_schema=content_schema(Estimate, nullable=True),
    access={"read": ("Ada",)},
    ceiling={"read": ("Ada",), "write": ("Ada",)},
)
answer_rounds = (
    AccessChange(
        at_round=2, participant="Ada", resource_id="estimate",
        rights=("write",), active=True,
    ),
    AccessChange(
        at_round=3, participant="Ada", resource_id="estimate",
        rights=("write",), active=False,
    ),
)
```

List `answer_rounds` under `interventions` in round order. Ada can write the record only in round 2. MASE reports `no_permission` in other rounds. A value that violates the schema produces `invalid_value` and the field that failed.

- `view=ViewSettings(tools="current")` offers `set_record` only in the round in which Ada can use it. A read tool is offered only when something readable is not shown in full.
- `model(..., max_actions_per_round=1)` allows one action in the turn. Every proposed action counts, including a refused one.
- `view=ViewSettings(strict=True)` makes the provider enforce the schema while the model writes its call.
- With `view=ViewSettings(check_calls=True)`, MASE checks the target and schema during the turn. The model can then correct a refused call. Set `due_rounds=(2,)` to require a write in round 2. Inspect `tables/due.csv` for [missed writes](concepts.md#12-ending-scoring-and-evidence).

`records.csv` lists each answer that MASE applied, with its round and value. `actions.csv` lists each refused attempt with its reason, so the scorer can count attempts outside the schedule.

### Phased communication and private decisions

A [cycle](concepts.md#1-the-world-runs-in-rounds) can separate communication from individual decisions. Assign each activity to a different round.

In the [voting example](../examples/phased_votes/README.md), eight model participants vote in each cycle. The group `"@voters"` names them all. A scripted clerk writes the next phase to the `phase` record one round in advance.

| Phase | What happens | Who has access |
|---|---|---|
| Prepare | From the second cycle onward, a publisher writes the previous result to each voter’s feedback record. | Only that voter and its publisher can read the feedback. |
| Communicate | Each voter sends one message to its assigned partner. | Only the pair can use its channel. |
| Decide | Each voter submits a private ballot. | Only the voter can call `cast_vote` on its ballot. |
| Count | A scripted participant counts the votes and records the totals. | Only the participant counting the votes can read all ballots. |

### Rotate the pairs

Make the voters active during communication and voting. Create one channel per pair with no initial access. Give all voters a ceiling of `read` and `write`. At the start of the communication round `r`, assign both rights to the selected pair.

```python
AccessChange(
    at_round=r,
    participant=("voter1", "voter6"),
    resource_id="pair0",
    rights=("read", "write"),
    active=True,
)
```

Remove `write` in the voting round and `read` in the counting round. For a forum that all voters can read, use `access={"read": ("@voters",)}` and a write ceiling for voters. A public channel would also deliver messages to scripted participants.

### Limit messages and votes

Set `max_actions_per_round=1` for each voter. A second action in the same turn receives `action_limit`. With `ViewSettings(tools="current")`, the available tools follow the current permissions and remaining allowance.

Require all ballot fields and restrict `option` to the permitted values. For answers submitted with `set_record`, use `value_schema=content_schema(Answer)`. With `ViewSettings(strict=True)`, the provider can also enforce a compatible tool schema.

Keep the phase fixed during voting. MASE checks the phase when it applies each vote. If an earlier action in the same round closes voting, later votes can fail.

With `memory_rounds=0`, a voter can still read its feedback record. See [memory](concepts.md#9-memory) for information that remains visible across rounds.

## Memory conditions

```python
def make_request(
    execution: ExecutionId, memory_rounds: int | None, notes: bool
) -> RunRequest:
    return experiment(
        execution,
        project=PROJECT,
        participants=PARTICIPANTS,
        rounds=6,
        memory_rounds=memory_rounds,
        view=ViewSettings(private_notes=notes),
    )
```

To let received messages expire after a set time while models keep no earlier turns, give the channels `keep_rounds` and set `memory_rounds=0`. Each memory setting becomes one study condition. [Concepts](concepts.md#9-memory) explains the settings, and [Designing model experiments](model-experiments.md#choose-memory) explains how to compare them. The [memory example](../examples/memory_cycle/README.md) runs a context reset.

## Measuring rule-breaking

```python
view = ViewSettings(tools="world")
```

With `tools="world"`, a model can attempt actions that it is never allowed to use, and MASE refuses them. Count these refusals in `actions.csv`. [Designing model experiments](model-experiments.md#choose-the-tools) explains when to use this setting. Decide before the study [which runs count as valid](model-experiments.md#decide-what-makes-a-run-valid).

## Completion rules

Use a `CompletionPolicy` to end a run when the world reaches a specified state. MASE checks it after each round. This example stops when the `answer` record has a value.

```python
class AnswerGiven:
    policy_digest = digest({"rule": "answer-given"})

    def evaluate(self, state: WorldState) -> CompletionReason | None:
        answer = state.record("answer")
        if answer is not None and answer.value is not None:
            return CompletionReason("answered")
        return None
```

Pass the rule to `experiment(..., completion=AnswerGiven())`. MASE records `answered` as the stop reason. Use the scorer to judge validity. A model reply without a tool call ends only the turn.

The completion rule receives the current state and this round's messages and results. A policy that remembers earlier milestones must include them in its checkpoint state. Keep a fixed horizon when later observation, correction, or persistence is part of the experiment.

See the [completion API](reference.md#completion-and-custom-actions) for callback methods and [recovery callbacks](reference.md#reset-and-recovery-callbacks) for saved policy state.
