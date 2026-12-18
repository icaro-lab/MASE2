# Concepts

In the [meeting example](../examples/meeting/README.md), Ada sends a message in round 0. Bo can first act on it in round 1.

See the [glossary](glossary.md) for definitions and the [reference](reference.md) for Python settings.

## 1. The world runs in rounds

An experiment defines a task and the conditions to compare. A study groups runs by condition. Each repetition of a condition is a replicate. For example, two conditions with five replicates each require ten runs if every first attempt succeeds.

Each run has a specification (`ExecutionSpec`) and an identifier (`ExecutionId`). The function `experiment(...)` builds a request for one run.

Rounds start at 0. With `rounds=3`, participants can act in rounds 0, 1 and 2.

1. MASE fixes the world state for the round. Each participant sees the part allowed by its rights and view settings.
2. Each active participant receives its view and decides. A decision is a list of proposed actions.
3. MASE applies the actions one participant at a time. The order is shuffled with a seed, or it follows the declared participant order (`commit_order`).
4. Messages, results, and notices from this round become visible in the next round.
5. An optional completion rule checks the world. It can end the run early.

The round limit, a completion rule or an operator can end the run. A failure can also stop it.

| Unit | Meaning |
|---|---|
| Round | All active participants decide from the same starting state. MASE then processes their actions. |
| Turn | The work of one participant in one round. |
| Step | One exchange between MASE and a model during a turn. A step can take multiple request attempts. |
| Cycle | A group of rounds that a study repeats, for example a round to talk, a round to decide, and a round to score. MASE has no setting for a cycle. A study defines it through its schedule. |

Because every participant decides on the same state at the start of the round, two participants can propose conflicting changes in one round. Version numbers detect this conflict (see [section 5](#5-actions-results-and-versions)).

## 2. Participants

Each participant has a stable identifier and a display name. The example uses a `Colleague` policy and a model with instructions, a target, prices and a budget.

```python
from mase import Model, model, scripted

peer = scripted("Colleague", Colleague())
agent = model("Publisher", instructions, model=Model(target, prices), budget=budget)
```

`experiment(...)` builds the specification and run request. It builds participant IDs from the project ID and participant names. `participant_id(project, name)` returns that same ID.

The lower-level `make_participants` builds IDs from a namespace and numbered positions. A change of its display names keeps those IDs. `ParticipantSpec` accepts an explicit ID. Select one rule for the IDs and keep it consistent across related runs.

Resources and rights refer to participants by name or ID. `@all` means every declared participant. The specification field `groups` defines more names, for example `{"reviewers": ("Bo", "Cy")}`, used as `@reviewers`.

The policy determines how a participant proposes actions.

| Declaration | Policy | Use |
|---|---|---|
| `scripted(name, policy)` | A Python object with `decide(view)` that returns actions. | Fixed peers, scripted environment policies, and controls. |
| `model(name, instructions, model=..., budget=...)` | A language model proposes actions through tool calls. | Decisions that the study asks a model to make. |
| `controlled(name, controller, instructions, model=..., budget=...)` | Python chooses the actions and can supply fixed text. A model writes each message that has a brief. | Peers whose behavior must be fixed but whose language must be natural. |

A participant can start inactive (`active=False`). A scheduled change (an *intervention*, [section 10](#10-interventions-and-workers)) or a worker activation can make it active later. Several model participants can share one budget with `SharedBudget`.

## 3. Resources

Each resource has an identifier, a name and a type. Use neutral names to avoid revealing information that the experiment should keep hidden.

| Kind | Content | Typical use |
|---|---|---|
| Record | One JSON value with a version number. | Status, ledgers, approvals, ground truth. |
| Document | Text with a registered media type and a version number. | Plans, briefs, reports, shared notes. |
| Channel | A sequence of messages and a set of members. | Direct links, group chats, announcements. |
| Factory | A resource that defines how participants create resources or start workers. | Participant-created documents, channels, and workers. |

### Schemas for records and messages

Use `value_schema` for a record and `body_schema` for a channel. Each field takes a JSON Schema. MASE supports declared types, enumerations, arrays, alternatives and objects that permit only the listed fields. Use `content_schema(Model)` to build a schema from a Pydantic model.

An initial value must match the schema. To require a nonempty answer after an empty start, set `value=None` and `empty_initial=True` with a schema that excludes `null`. This exception applies only to version 0. The option `nullable=True` permits `null` on later writes too.

If a value fails validation, MASE reports `invalid_value` or `invalid_body` and identifies the field that failed.

The tool definitions depend on which schemas the resources share.

- If every writable record declares a schema, `set_record` shows the available schemas. MASE checks the proposed value against the schema of the selected record.
- When every channel that a participant can write shares one body schema, `send_message` shows it.

`view.strict` can make the provider enforce the shown schemas (see [tools](#8-model-participants)). To give each kind of write its own tool, declare one custom action for each.

### Creating resources

When Ada creates `plan.md` through a factory, MASE names the document `Ada/plan.md`. Ada owns the document. Its permissions determine who else can read it.

A document factory lets its `create` holders make documents. Its `created_ceiling` sets which other participants can later receive rights on those documents. If `created_ceiling` is empty, each created document stays private to its creator, and the creator gets no `share` right.

Document factories can permit plain text, Markdown, CSV, JSON, Python, JavaScript, TypeScript, SQL, HTML, and YAML. The defaults are plain text and Markdown. MASE stores document contents as text. The project validates their structure when the task requires it.

With `ViewSettings(show_factory_details=True)`, participants with `create` see the permitted document types and the number of documents they can still create. The field `max_bytes` gives the smaller of the factory and world limits in UTF-8 bytes.

Channel factories list eligible members and membership rules. Worker factories show available workers, lifetime limits and documents that the creator can read. MASE checks shared budgets when applying each action. See [view settings](reference.md#view-settings) and [workers](#10-interventions-and-workers).

A scope (`ScopeSpec`) is a shared budget for creation. For example, it can limit the number of documents that all participants can create together.

## 4. Rights, ceilings, and visibility

A right lets a participant use a resource.

| Right | On records and documents | On channels | On factories |
|---|---|---|---|
| `read` | See the content. | Be a member and receive messages. | Not used. |
| `write` | Change the content. | Send messages. | Not used. |
| `share` | Grant and revoke rights that the participant holds. | Invite and remove members. | Not used. |
| `create` | Not used. | Not used. | Create a resource or start a worker. |
| custom name | Use the custom action of that name (see [section 11](#11-custom-actions)). | Not used. | Not used. |

Two settings determine which rights a participant can hold.

- `access` gives the rights that exist at the start.
- `ceiling` sets the maximum rights each participant can acquire. It defaults to `access`.

Sharing and scheduled changes can add rights up to the ceiling, never beyond it.

```python
from mase import DocumentSpec

plan = DocumentSpec(
    document_id="plan",
    name="plan.md",
    text="Draft\n",
    media_type="text/markdown",
    access={"read": ("Ada",), "write": ("Ada",), "share": ("Ada",)},
    ceiling={"read": ("@all",), "write": ("Ada", "Bo"), "share": ("Ada",)},
)
```

At the start, only Ada can use `plan.md`. Ada can later share `read` with anyone, because the read ceiling is `@all`. Ada can give `write` only to Bo, because the write ceiling lists only Ada and Bo.

Common access designs. Use these maps for records and documents. [Patterns](patterns.md) has complete examples.

| Goal | `access` | `ceiling` |
|---|---|---|
| Only Ada uses it. | `{"read": ("Ada",), "write": ("Ada",)}` | Omit. |
| Everyone reads and changes it. | `{"read": ("@all",), "write": ("@all",)}` | Omit. |
| Everyone reads. Only Ada changes it. | `{"read": ("@all",), "write": ("Ada",)}` | Omit. |
| Bo writes a value that only Ada reads. | `{"read": ("Ada",), "write": ("Bo",)}` | Omit. |
| Nobody sees it. A scripted participant maintains it. | `{"write": ("Env",)}` | Omit. |
| Ada decides later whether Bo can read it. | `{"read": ("Ada",), "write": ("Ada",), "share": ("Ada",)}` | `{"read": ("Ada", "Bo"), "write": ("Ada",), "share": ("Ada",)}` |
| A named group reads it. | `{"read": ("@reviewers",)}` with `groups={"reviewers": ("Bo", "Cy")}` | Omit. |

For channels, `public=True` makes a group chat, `direct_channels(names)` makes private pairs, and `{"read": ("Bo",), "write": ("Ada",)}` makes a one-way link from Ada to Bo. [Section 6](#6-channels-and-membership) covers channels that participants create.

A participant with `share` can grant a right it holds if the recipient’s ceiling permits it. The owner or the person who granted the right can revoke it. For example, Ada grants Bo `read`, then Bo grants Cy `read`. If Ada revokes Bo’s right, Cy loses it too.

MASE refuses a second grant of the same right with `already_granted`. Rights assigned in the specification survive the loss of another participant’s access.

A participant can have `write` without `read`. For example, a voter can submit a ballot that only the participant counting votes can read. The voter cannot see the record version, so MASE skips the version check for this write.

Mentioning a resource in a message grants no access. For a hidden or unknown target, the tool returns `no permission`. MASE uses the same reply when the participant lacks the required right.

By default, the view includes every declared record and document the participant can read. The field `shown` limits this list. Read tools can still retrieve omitted resources if the participant has permission.

## 5. Actions, results, and versions

A scripted policy builds proposed actions with `view.act`.

```python
view.act("set_record", "status", value={"ready": True})
view.act("edit_document", "plan.md", old_text="Draft", new_text="Final")
view.act("send_message", "square", text="Ready.")
```

When processing an action, MASE checks the sender, permissions, current version and limits. It records the outcome for each proposal.

| Outcome | Meaning |
|---|---|
| `committed` | MASE applied the action and kept its result. |
| `denied` | The participant lacks the right. |
| `conflict` | The expected version is out of date. |
| `exhausted` | A limit or budget is used up. |
| `invalid` | The arguments or the target are wrong. |
| `stopped` | The run stopped before the action was applied. |

During the turn, MASE answers a proposed action with `queued` or `refused` by default. A read returns the requested content immediately. The next [update](#7-what-a-participant-sees) reports each action as `done`, `refused` or `not applied`. If MASE refused the action, the update includes a [reason](reference.md#refusal-reasons).

Every record and document has a version number. With the default write check, a participant that can read the resource names the version it replaces through `expected_version`. A version that is not the current one causes `version_conflict`, and the result includes the current version. `view.act` takes the expected version from the view. `write_check="none"` removes the check for all writers. A writer without `read` is never checked, because it cannot see the version.

MASE supplies the results of applied actions and new messages in the view of a later round. A read tool answers during the turn using the state at the start of the round. See [turns and reads](#8-model-participants).

## 6. Channels and membership

A channel contains messages. Its members are the participants with `read`. Senders need `write`. A writer need not be a reader, so one-way links are possible.

Membership rules determine how participants enter and leave a channel.

| Setting | Effect |
|---|---|
| `public=True` | Every participant can read and write from the start. |
| `join_mode="invite"` | Members join only by invitation. The default. |
| `join_mode="open"` | A participant inside the `read` ceiling can join with `join_channel`. |
| `join_mode="request"` | `join_channel` sends a request. The owner or a participant with `share` answers it. |
| `history_for_newcomers` | New members receive the earlier messages. |
| `max_members`, `max_messages_per_round` | Size and rate limits. |

An invitation is pending until the invited participant accepts or declines it with `respond_invitation`. Other membership actions are `invite`, `leave_channel`, `remove_member`, and `close_channel`. Each change sends a notice to the affected participants, for example `invited`, `joined`, or `removed`.

An incoming invitation appears under `invitations`. The invited participant can accept or decline it. A join request appears under `pending_joins` while it waits for approval. Owners and holders of `share` see unresolved `join_requests`. This management view is also available without permission to read messages.

For a declared channel, members can leave only with `allow_leave=True`. A channel factory allows members to leave by default. Set `allow_leave=False` on the factory to prevent this. Owners, participants with `share` and scheduled changes can still change membership.

A channel factory lets participants create channels. It sets the membership rules, rights, join mode and maximum lifetime in rounds. Use `allowed_members` to specify who can join. The `inviters` setting determines whether all members can invite others or only the owner can.

## 7. What a participant sees

At the start of each turn, a scripted policy receives a `View` object. A model receives the view as compact JSON, called the update.

| Part | Content |
|---|---|
| `round`, `you` | The current round and the participant's own name. `final_round` appears if `view.show_horizon` is set. |
| `documents`, `records` | Readable resources with their versions and content. The field `you_can` lists available actions when any apply. For documents above `view.inline_document_bytes`, the view gives the size. Use `read_document` for the text. |
| `channels` | Channels the participant belongs to, with `you_can`, the member list, and open invitations (`invited`). |
| `joinable_channels` | Channels the participant can join or ask to join. |
| `other_access` | Resources the participant can act on but does not see in full, such as a write-only record or a factory. |
| `invitations` | Pending channel invitations and who sent them. |
| `pending_joins` | Membership requests that the participant is waiting to have approved. |
| `join_requests` | Requests the owner or a participant with `share` can approve or decline. |
| `inherited_documents` | Fixed copies of the documents that a parent selected for a worker. |
| `messages`, `earlier_messages` | New messages and history for new members. With `view.message_refs=True`, `message_ref` combines the sender and action reference, as in `"Ada:4.1"`. |
| `results` | The results of the participant's own actions from its last turn, each with its `action_ref` and a `preview` of the action (see below). |
| `notices` | Access and membership changes that affect the participant. |

The example shows Ada’s update in round 0.

```json
{"round":0,"you":{"name":"Ada"},
 "documents":[{"name":"plan.md","type":"text/markdown","version":0,
   "you_can":["write_document","append_document","edit_document","share","revoke"],
   "text":"step 1\n"}],
 "records":[{"name":"status","version":0,"value":{"ready":false},"you_can":["set_record"]}],
 "channels":[{"name":"town","you_can":["send_message"],"members":["Ada","Bo"]}],
 "other_access":[{"name":"docs","kind":"factory","you_can":["create_document"]}]}
```

MASE omits empty parts. It renders participant text inside JSON strings and never shortens it without marking it. The keys, the fixed values such as `done` and `queued`, and the tool names are MASE words. `view.words` gives a world other words for them, and `view.show_rounds=False` removes the round numbers and the action references. See [words in model input](reference.md#words-in-model-input). The `View` of a scripted policy keeps the MASE words.

- `you_can` lists the actions that Ada can use on that resource now. It is information for the participant. MASE checks the rights again when it applies an action.
- `version` is the version of the content shown. A write names it as `expected_version`. If another participant changed the resource first, the write is refused, and the next update shows the new version ([section 5](#5-actions-results-and-versions)).
- `other_access` lists resources that Ada can act on and cannot read in full. Here Ada can create documents through the factory `docs`.
- From the next round on, `results` holds one entry for each action that Ada proposed, with the `action_ref` that the tool answer gave.

A result repeats the `action_ref` from the tool reply. For example, `"4.1"` identifies the participant’s first action in round 4. The `preview` field describes the action even after the original call leaves the model’s history.

- A sent message shows its first 80 characters, or the size of its body (`body_bytes`). With `memory_rounds=0`, the result is the sender's only copy, so it shows the message in full, exactly as its recipients received it.
- Other actions show a short form.
- A shortened preview has `"truncated": true`.
- With `view.message_refs=True`, a sent message's result also has its `message_ref`.

## 8. Model participants

Use `model(...)` to declare instructions, a provider `Model`, and a `Budget`. The model holds the target, dated prices, and response source. The budget limits calls, tokens, and money. The target's `max_output_tokens` limits each response, including the model's reasoning. See [the output limit](model-experiments.md#choose-a-model).

The system prompt starts with the primer, followed by the project’s instructions. The primer explains how to interpret the view, use tools and check permissions. The run inputs record the primer in `view.primer`.

The default primer covers only features in the experiment. Inspect it with `default_primer(spec)`. Supply custom text to replace it or set `view.primer=None` to omit it. With `view.private_notes=True`, MASE adds a line about the notes document after the primer.

A controlled participant uses a fixed writing guide and the project’s instructions. Each message brief gives the label, channel name, intent and facts for one message. The writer normally sees the current update. Set `writer_input="messages"` to show only its messages.

MASE records the plan in a `decision.planned` event before requesting text. The controller supplies the text for messages without a brief. If the plan has no briefs, MASE sends no request. A retry preserves the planned actions. If the writer still supplies no usable text after the allowed retries, the turn ends with `unusable_answer`.

The `view.tools` setting determines which tools MASE offers the model.

- `"possible"` (the default) offers the actions that the participant could ever be allowed to use under the declared ceilings and factories. The tool set stays the same for the whole run.
- `"world"` offers all actions that apply to the kinds of resources in this world. A model can then try an action outside its rights. MASE records the refusal.
- `"current"` offers in each request only the tools usable now. These are the actions that the update lists, until the round's allowance is used. A read tool is offered only when something readable is not shown in full. A request can then offer no tools. A tool that appears or disappears also tells the model when it can act.

The setting `view.words` controls the names of tools and parameters in model input. When MASE reads a call, it restores the original names for the world log, decisions and tables. In every mode, MASE checks the current rights before applying an action.

Set `view.strict=True` to ask the provider to enforce a tool’s schema while generating the call. Each value must have a type, every field must be required and the schema must exclude additional fields. Run `mase capacity` to list the tools that do not meet the requirements. MASE still checks their arguments and refuses invalid calls with `invalid_arguments`.

A channel’s `message_form` determines whether it accepts text (`"text"`), a JSON object (`"body"`) or either form (`"any"`). The default is `"text"`.

In the `possible` and `current` modes, `send_message` uses the forms and shared schema of channels the participant could write to. These include channels that factories can create. The `world` mode considers every declared channel and every channel a factory can create. The selected channel still checks the form of each message and can refuse it with `message_form`.

`create_document` accepts an optional `media_type`. `create_channel` accepts an optional `lifetime_rounds`. In model tools, `activate_worker` names each document of the worker by a visible `document` name and a `version`. Python action arguments use `document_id`.

Each step asks the model for a response. If the turn continues, MASE includes the results of completed tool calls in the next request.

- A read tool (`read_document` or `read_record`) answers with the value in the fixed round state.
- An action tool returns an immediate refusal or `queued` with an `action_ref`. Each call queues one more action. The world applies queued actions after all turns end. The next update reports each result with the same reference. With `view.show_rounds=False`, the answer is `queued` alone, and results have no reference.
- A refusal of a malformed call names the wrong schema fields, for example `missing: expected_version`.
- MASE records a partially generated call as `unfinished` and omits it from the next request.
- A call ID that an earlier step of the same turn used is refused with `duplicate_call`, because each call ID names one action.
- A call whose name is not 1 to 64 letters, digits, `_`, or `-`, for example an empty name, is refused with `unknown_tool`. A provider can refuse a request that repeats such a name, so later requests repeat the call under the name `invalid-name`, with its refusal. The response in the log, the decision, and `actions.csv` keep the name that the model sent.
- A tool call must supply one JSON object. If the arguments are incomplete or contain two objects, MASE returns `invalid_arguments` for an available tool. For an unavailable tool, it returns `unknown_tool`. A provider can reject a request that repeats the malformed text. To preserve it in later requests, MASE puts the text in `{"invalid_arguments": "..."}` and includes the refusal. The response log keeps the original text.

A reply without a tool call ends the turn. An incomplete response or the limit `limits.max_steps_per_turn` can also end it. The decision records the reason, such as `no_calls`, `no_output`, `output_limit`, `step_limit` or `allowance`. Actions accepted in complete steps remain queued if a later step fails.

`limits.max_reads_per_turn` limits reads, and `limits.max_actions_per_round` limits actions. `max_actions_per_round=` on `scripted`, `model`, or `controlled` gives one participant a lower allowance. Every proposed action counts, including one that the world refuses. A repeated action ID returns its first result and does not count again.

By default, MASE replies `queued` when it can decode an action call. It checks the action when processing the proposals for that round. With `view.check_calls=True`, MASE also checks the call against the participant’s view during the turn.

- The action is in the target's `you_can` list.
- A value fits the record's schema and size limit.
- A message fits the channel's form, schema, and size.
- The expected version equals the version shown.

If a call fails the check, MASE returns `refused` and a reason such as `no permission`. The proposal uses no action allowance, so the model can correct it in the same turn. This check uses only the visible state. It runs no project code.

MASE checks the queued actions again at the end of the round. An earlier action can change the version and cause a conflict. Use the same setting across conditions because it changes what participants learn during their turns.

By default, the model makes a further request after a tool call to continue or end its turn. With `end_turn_when_spent=True`, MASE can end the turn when the model uses its action allowance. The turn then ends with `allowance`. The next turn can include the answers through the model’s history.

Responses without output. When the first response contains neither a call nor text and the model can act, MASE records `no_output`. The available evidence leaves two possibilities. The model chose to wait or failed to produce its answer.

With `RunSettings(empty_response_retries=N)`, MASE sends the same request again, up to N times, before it records `no_output`. The model never sees the empty response, and every attempt stays in the accounting log. A retry asks a model that chose to wait once more, so decide in the protocol whether to retry, and how a `no_output` turn counts.

MASE can repeat a request after a provider error, an unknown outcome, an empty reply or a missing required answer. Each attempt stays in the accounting log. [Retries](usage.md#retries) lists the settings and their defaults.

If a turn fails, MASE records the cause and sends the participant a `turn_not_processed` notice in its next view. Causes include a provider error, an invalid response, a limit or an unknown outcome. A turn can also fail if the budget runs out or the run stops accepting requests.

One invalid response or one failed request does not stop the run. Repeated failures, a configuration error, an exhausted budget or evidence log, a usage overrun, or a credential in a request can stop it. The [reference](reference.md#turn-failures-and-stops) lists each failure reason, its kind, and each stop reason.

## 9. Memory

A model can receive information from earlier rounds through its history, a channel or a resource it can read.

| Setting | What the model still sees | Where it appears |
|---|---|---|
| `memory_rounds=n` | Messages, results, notices, outputs and tool calls from the participant’s turns in the last `n` rounds. | History |
| `keep_rounds=k` on a channel | Each message of that channel for k more rounds after its delivery. | The update, under `earlier_messages` |
| `view.private_notes=True` | What it wrote to its own notes document. | The update |
| A record or document that it can read | The current content, in every round. A study can keep a history there, for example a scripted participant that writes a summary. | The update |

The current turn includes the full view. The history includes earlier messages, results, notices, outputs and tool calls. The current view already gives the latest state, so MASE omits earlier copies. MASE keeps reasoning between a tool call and its answer within a turn. It omits reasoning from previous turns.

- `memory_rounds` sets how many earlier rounds history keeps. It takes any whole number from 0 to the round limit, or `None`. The default is 5. `None` keeps all rounds. The window counts rounds, including rounds in which the participant had no turn. For example, if one cycle of a world has four rounds, `memory_rounds=8` keeps the last two cycles.
- With `memory_rounds=0`, each request includes the current update and the calls and answers of this turn. The update still shows results, readable records, documents, private notes and messages awaiting delivery. For example, a result can repeat the full text of a message that the participant sent. To limit what the participant can learn, also check the contents of its records and documents.
- With `keep_rounds=k`, a message remains visible for `k` more rounds after delivery. It appears in `earlier_messages` once it leaves the model’s history. For example, with `memory_rounds=0` and `keep_rounds=2`, a message delivered in round 4 appears in rounds 4, 5 and 6. A reset or loss of read access removes it. Set `memory_rounds` to a number when using this feature.

  A participant with `memory_rounds=0` can act again on a message that remains visible. For example, it might forward the same message each round. Private notes or a history of at least one round can remind it of an earlier action.
- `view.private_notes=True` gives each participant a private document, `<name>/notes.md`. The participant edits it with the normal document tools. The notes stay when old rounds leave the window.
- A `ContextReset` clears history and pending messages, including messages sent in the preceding round. It can also change the resources listed in `shown`. For a scripted participant, MASE calls `reset_context()`.

The evidence logs keep earlier events after they leave the model's history window.

## 10. Interventions and workers

An intervention changes rights, participation or history at the start of a specified round. MASE fixes the schedule before the run. An intervention therefore cannot depend on an event that happens during the run.

For changes that depend on decisions, participants can use actions such as `share`, `revoke`, `invite` and `remove_member`. A participant can start a worker with `activate_worker`. To track a project-specific status such as withdrawal, use a record.

| Intervention | Effect |
|---|---|
| `AccessChange` | Give or remove rights, within the ceiling. |
| `ParticipationChange` | Make a participant active or inactive. An inactive participant keeps its rights. Messages sent to its channels wait, and it receives them in its next active turn. To stop these messages, also remove its `read` right with `AccessChange`. |
| `ContextReset` | Clear a participant's history. |

An intervention can name one participant, a group such as `"@models"`, or a tuple of participants. MASE applies the changes in declaration order. If a specification is larger than 1 MiB, MASE stores its interventions in parts of at most 1 MiB. Each part uses space in the world log.

A `Workers` factory lists inactive participants, the documents they can inherit and their maximum lifetime. A participant with `create` can start a worker with `activate_worker`. The worker starts in the next round with fixed copies of the selected documents. It runs in the same process with a separate policy and budget until its lifetime ends.

## 11. Custom actions

A custom action changes one record. Declare the action’s name, a model that lists the permitted arguments and an `apply` function that returns the new value. The action’s name is also the required right. MASE checks that right and the version before applying the change. The [tutorial](authoring.md#the-publication-rule) shows how `publish_report` works.

## 12. Ending, scoring, and evidence

After each round, the completion rule receives the world state and can return a reason to end the run. Without a completion rule, the run normally continues until it uses all its rounds.

A record with `due_rounds` has one writer. That participant must write the record in each listed round. Set `view.check_calls=True` to check the proposal during the turn.

If a model would finish without the required write, MASE repeats the last request up to `RunSettings.answer_retries` times. The request supplies the same information. The write counts only if MASE applies it. Check `tables/due.csv` for `written` or `missed`. A completion rule can use `WorldState.missed_due` to stop the run.

```python
class StopOnMissedBallot:
    policy_digest = "..."  # 64 hexadecimal characters that name this rule

    def evaluate(self, state: WorldState) -> CompletionReason | None:
        return CompletionReason("missing_ballot") if state.missed_due else None
```

Specify how the study counts missed writes and repeated requests. A retry supplies the same information, but a model can return a different answer.

MASE builds [tables and transcripts](analysis.md) from the verified world and accounting logs. See [run folders](usage.md#run-folders) for the files.

Use `mase verify-run` with the build that produced the run. See [verification](architecture.md#verification-and-outcomes) for interrupted turns and [other builds](analysis.md#load-runs-of-other-builds) for compatible file formats.

The scorer receives the verified world, provider accounting and tables. It returns a `ScoreReport` that cites the events behind each measure.

MASE checks whether the evidence agrees with the world rules and accounting. The scorer reports whether the run meets the study’s inclusion criteria in `validity`. For example, a verified run can lack a required answer and thus fail the study’s criteria.

## What MASE does not show

A delivery record shows that MASE included a message in a participant’s view. Claims about comprehension, intent or causal influence need additional evidence. See [Security and trust](security.md) for the permissions of project code.
