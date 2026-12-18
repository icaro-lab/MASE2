# Reference

Use the [glossary](glossary.md) for the meaning of a term. [Concepts](concepts.md) explains how the settings interact.

Import the public author types from `mase`, for example `from mase import ExecutionSpec, Limits`. The [exports](#exports) section groups them by purpose.

## Parallel studies

`Study.open(path, conditions=..., replicates=...)` saves the plan. Set `vary` at creation to allow specific inputs to differ between replicates.

`await study.run_many(experiment, *, conditions=None, replicates=None, max_concurrent_runs, transport=None, transports=None, allow_network=False)` returns a list of `RunResult` objects. The factory takes `(execution_id, condition, replicate)`. Each result identifies its condition and replicate. See [Plan replicates](model-experiments.md#plan-replicates) for limits and recovery.

## Optional run controls

To run export and scoring on separate threads, pass a `ThreadPoolExecutor` as `export_executor` to `run_application_async`. MASE also uses the pool for verification and closing files. Keep the pool open until the run returns. Use this option only when the callbacks can run safely on other threads. By default, the calling thread performs this work.

During `post_response`, a transport can call `mase.agents.steps.current_dispatch()` to identify the request. The function returns a copy of the reservation. It includes the execution, participant, step, attempt and dispatch identifiers. Outside that request, the function raises `LookupError`.

## Declaring an experiment

The tables show Python parameter lists. Pass each parameter after `*` by name. A parameter before `/` takes a positional argument. The symbol `...` indicates a default that Python creates or supplies. The provider tables omit optional settings that the tutorial leaves unchanged.

`experiment(execution_id, *, project, participants, rounds, ...)` builds an `ExecutionSpec` and a `RunRequest` from one declaration. Its resource arguments (`records`, `documents`, `channels`, `factories`, `scopes`, `groups`, `interventions`) and settings (`view`, `limits`, `memory_rounds`, `commit_order`, `seed`) are the specification fields below. It also takes `custom_actions`, `completion`, `scorer`, `scorer_identity`, `shared_budgets`, `settings`, `setup`, `project_manifest`, `resumable`, `keep_state`, and `transcripts` (see [transcripts](usage.md#transcripts) for the default).

| Name | Purpose |
|---|---|
| `Project(path, id, version, lockfiles=(), data=(), exclude=())` | The research project. Each run keeps its Python and SQL files, and the files and folders that `data` names. `exclude` names folders that MASE does not keep with the run. Both take paths relative to `path`. When `path` is in a Git repository, `run.json` also names its commit. See [identify a run's code](usage.md#inspect-and-verify). |
| `scripted(name, policy, *, active=True, shown=None, max_actions_per_round=None)` | A participant with a Python policy. |
| `model(name, instructions, *, model, budget, payer=None, active=True, shown=None, max_actions_per_round=None, end_turn_when_spent=False)` | A participant controlled by a language model. With `end_turn_when_spent`, its turn ends once it has queued its allowance. See [turns](concepts.md#8-model-participants). |
| `controlled(name, controller, instructions, *, model, budget, controller_digest=None, payer=None, active=True, shown=None, max_actions_per_round=None, output_format="json_schema", writer_input="update")` | A participant whose code picks the actions and whose model writes the message text. |
| `Model(target, price, source="network")` | Provider target, dated prices, and `"fixture"` or `"network"`. |
| `Budget.for_model(model, *, max_calls, max_cost_nanodollars, input_token_budget=None, output_token_budget=None)` | Derive the token budgets from the model’s limits, or set independent totals for the run. |
| `Budget(max_calls, max_input_tokens, max_output_tokens, max_cost_nanodollars)` | Limits that MASE checks before it sends a provider request, for one participant or one shared budget. |
| `SharedBudget(payer_id, members, budget, max_preflights=None)` | One budget for several model participants. Members set `payer=payer_id`. `max_preflights=None` uses `budget.max_calls`. With zero, MASE sends no count request to the provider. |
| `Workers(factory_id, workers, max_lifetime_rounds, access=..., allowed_documents=(), scope_id=None, name=None)` | A worker factory. `workers` names inactive participants. |
| `participant_id(project, name)` | The stable ID that `experiment` gives a participant. |
| `direct_channels(names, *, prefix="dm", message_form="text")` | One private channel for each pair of names, with the given [message form](#resources). For simple names the ID and name are `dm-Ada-Bo`. Other pairs get a digest ID and the name `dm Ada & Bo`. The name is the ID when that readable name would repeat or exceed 128 characters. |

A scripted policy is any object with `decide(view)` that returns a tuple of actions. An optional `policy_digest` attribute identifies it in the evidence. A policy that receives a context reset needs `reset_context()`. A resumable run needs `checkpoint_state()` and `restore_checkpoint()`. `StatelessPolicy(policy)` supplies both for a policy without memory.

The fields below describe the specification built by `experiment(...)`. For direct control, supply `ExecutionSpec` to `prepare_run_request`.

## Policy views and actions

A scripted policy implements `decide(view: View) -> tuple[Action, ...]`. It receives one permission-filtered view per turn. Return `()` to take no action. MASE checks proposals when it applies them.

| Member | Meaning |
|---|---|
| `view.round`, `view.you`, `view.participant_id` | Current round, display name, and stable participant ID. |
| `view.record(name)` | A shown `RecordView`, or `None`. Its `value` is JSON and its `version` identifies the value. |
| `view.document(name)` | A shown `DocumentView`, or `None`. `text` can be `None` when the document exceeds the inline limit. |
| `view.channel(name)` | A visible `ChannelView`, or `None`. `members` lists members and `invited` lists open invitations. Both are `None` when member lists are hidden. |
| `view.rights(name)` | Active rights in this view, as a tuple of strings. |
| `view.can(right, name)` | Whether this view lists the named right. MASE checks the right again when it applies the action. |
| `view.messages`, `view.earlier_messages` | New messages and supplied history. Each message has sender, channel, round, `message_ref`, nullable text, and JSON body. |
| `view.results` | Earlier action results, including outcome, reason, target, version, action ID, and a message reference for an applied send. |
| `view.permissions` | Active rights, pending membership, join requests for the owner and the holders of `share`, and optional factory choices. |
| `view.notices` | Notices supplied in this view. |
| `view.inherited` | The fixed copies of documents that a worker got when it was activated. |
| `view.is_empty` | Whether the view contains no new messages, earlier messages, results, or notices. It can still contain state. |

Use display names with these lookup methods. A missing shown record can still be readable through a permitted read action. Test for `None` before accessing a lookup result.

`view.act(action, target, *, version=None, arguments)` creates an `Action`. It sets the execution ID and the participant ID, and it gives the action an ID. It replaces a participant name in `participant`, `invite`, or `worker` with the ID. For a shown record or document, it fills an omitted version from the view.

The Python argument is `version`. The resulting action and model tool schema use `expected_version`. Keep that distinction when moving between Python policies and tool calls. Creating an action does not apply it. Return the action from `decide` to propose it.

For a versioned model tool, `expected_version` is required. Its schema has separate `anyOf` branches for a nonnegative integer and `null`. Supply the JSON integer shown in the update or read result, such as `0`. Use `null` only when no version is shown. MASE refuses strings, booleans, and negative versions before it queues the action.

## Completion and custom actions

A completion object declares `policy_digest` and implements `evaluate(state: WorldState) -> CompletionReason | None`. MASE calls it after it applied all actions of a round. Return `None` to continue, or `CompletionReason("name")` to stop.

`WorldState` includes the round, last event number (`frontier_sequence`), records, documents, channels, messages and results. The methods `record(name)` and `document(name)` return a view or `None`. Messages and results cover the current round. The completion rule can see resources hidden from participants and must leave the state unchanged.

A `CustomAction` declares a Pydantic model that rejects unknown arguments. Its callback has the following signature.

```python
from collections.abc import Mapping
from pydantic import BaseModel
from mase import ActionContext, JsonValue

def apply(
    context: ActionContext,
    value: JsonValue,
    arguments: BaseModel,
    reads: Mapping[str, JsonValue],
) -> JsonValue:
    ...
```

The project implements the callback. The `context` argument identifies the run, participant, action, target, round, current version and declared configuration. Use `participant_name` for the displayed name and `participant_id` for the identifier. Models see record values exactly as the callback writes them. The `value` argument holds the current record value. MASE passes an instance of the declared model as `arguments`.

Declare extra record IDs in `CustomAction.reads`. The callback receives their current values in `reads`, a read-only mapping, even when the participant lacks read access. A lookup of an undeclared record raises `AuthoringError` with the record ID. The project must control any disclosure through its result. Return the new target value, and do not change the inputs. MASE does the permission checks and the version checks, and it applies the change.

Raise `ActionRejected(reason, message=None)` to refuse an action. MASE records `invalid` and the reason code. A participant with read access sees the reason and message in its next view. MASE removes control characters and keeps the first 200 characters.

Any other exception is an error in project code. It fails the run with the stop reason `execution_failure` and the error type `ActionFailure`. The error report identifies the original exception type. For an undeclared read it also names the reason `undeclared_read` and the record. Test custom actions with offline fixtures before a run with a real model.

A script can call `view.act("publish_report", "report", note="ready")`. By default, a model supplies one object, for example `{"target": "report", "expected_version": 0, "note": "ready"}`. The names `target` and `expected_version` and their replacements in `view.words` are reserved.

## Scorers and saved evidence

A scorer implements `(world: VerifiedWorld, accounting: VerifiedAccounting | None, tables: RunTables) -> ScoreReport`. Supply its `ScorerIdentity` with the callback. It runs after export verification. Derive reported results from these saved inputs.

`world.execution` returns the specification. `world.state` returns a copy of the final state. `resources` contains each resource ID, version, and value. `world.events()` yields a copy of each verified event. Use event order when a measure depends on state at an earlier action. Final state alone cannot show that ordering.

Build the report with `score_report(world, accounting, identity, validity=..., useful_completion=..., metrics=..., reason_codes=...)`. The function links the report to its exact inputs. Each `MetricResult.evidence_sequences` entry cites a world event.

The project defines scientific validity and the conditions of its task. `validity_findings` and `attempted` in `mase.scoring` return the facts that such conditions often need. See [run validity](analysis.md#judge-run-validity).

To score completed runs again with a fixed scorer, use `Study.score` or `score_run`. See [score a study again](analysis.md#score-a-study-again). See [Analysis](analysis.md) for table fields and evidence limits.

## Reset and recovery callbacks

A scripted policy targeted by a context reset or worker activation needs `reset_context()`. Use `StatelessPolicy` when the policy keeps no state. Resumable policies, controllers, and completion rules also need `checkpoint_state() -> PolicyCheckpoint` and `restore_checkpoint(checkpoint) -> None`.

`StatelessPolicy`, `StatelessController`, and `StatelessCompletion` supply empty checkpoint behavior for callbacks without memory. Stateful callbacks must restore the same behavior in a new instance. See [how to resume a run](usage.md#pause-and-resume).

## Execution specification

`ExecutionSpec` declares one run.

| Field | Default | Meaning |
|---|---|---|
| `schema_version` | `3` | Specification format version. |
| `execution_id` | required | Unique ID of this run. |
| `rounds` | required | Number of rounds. Rounds count from 0. At most 10,000,000. |
| `seed` | derived from the ID | Seed for the shuffled commit order. |
| `commit_order` | `"shuffled"` | MASE uses a seeded shuffle with `"shuffled"` and the participant list order with `"declared"`. |
| `memory_rounds` | `5` | Number of earlier rounds to include in [history](concepts.md#9-memory), from 0 to the round limit. Use `0` for none or `None` for all. |
| `view` | `ViewSettings()` | What participants see. See [view settings](#view-settings). |
| `participants` | required | The participants. At most 1,000,000. |
| `groups` | `{}` | Named sets of participants, used as `@name` in access maps. `@all` always exists. |
| `records` | `()` | Declared records. |
| `documents` | `()` | Declared documents. |
| `channels` | `()` | Declared channels. |
| `scopes` | `()` | Shared creation limits. |
| `factories` | `()` | Document, channel, and worker factories. |
| `provider_payers` | `()` | Shared provider budgets for groups of model participants. |
| `interventions` | `()` | Scheduled changes. See [interventions](#interventions). |
| `completion_policy_digest` | `None` | The `policy_digest` of the completion rule, when one is used. |
| `limits` | `Limits()` | The limits of the run. See [limits](#limits). |

## Participants

`experiment(...)` builds one `ParticipantSpec` for each participant.

| Field | Default | Meaning |
|---|---|---|
| `participant_id` | required | Stable UUID. |
| `name` | required | Display name. Names are unique. |
| `active` | `True` | Whether the participant takes turns from round 0. |
| `mode` | `"scripted"` | `"scripted"`, `"live"`, or `"controlled"`. |
| `policy_id` | `"local"` | Name of the policy kind. |
| `policy_version` | `"1"` | Version of the policy kind. |
| `policy_digest` | `None` | Digest that identifies the exact policy. When set, the supplied policy must match it. |
| `shown` | `None` | Declared records and documents shown in full. `None` shows all readable ones. |
| `max_actions_per_round` | `None` | Actions this participant can propose in one turn, at most `limits.max_actions_per_round`. `None` uses that limit. |
| `end_turn_when_spent` | `False` | End a model turn when it has queued all permitted actions. MASE sends no further request in that turn. |

## View settings

`ViewSettings` is the `view` field of the specification.

| Field | Default | Meaning |
|---|---|---|
| `tools` | `"possible"` | `"possible"` includes actions the participant could acquire permission to use. `"world"` includes all actions for resource types in the world. `"current"` includes only [tools](concepts.md#8-model-participants) available for the current request. |
| `strict` | `False` | Ask the provider to enforce tool schemas. Each field must be required and have a type. The schema must exclude defaults and additional fields. Use `mase capacity` to identify tools that cannot use this setting. |
| `identity_view` | `"names"` | `"names"` shows participant names. `"ids"` shows participant IDs. |
| `show_horizon` | `False` | Show `final_round` in each view. |
| `show_channel_members` | `True` | Show the members and open invitations of each channel. |
| `show_factory_details` | `False` | Show [factory choices](concepts.md#3-resources) to participants with `create` rights. |
| `primer` | The MASE primer | The world primer for tool-using model participants. The default keeps only the parts for features that the world has. Supply custom text to replace it, or `None` to omit it. See [model participants](concepts.md#8-model-participants). |
| `inline_document_bytes` | `8192` | Documents up to this size are shown in full. Larger documents show their size. Participants use `read_document`. |
| `private_notes` | `False` | Give each participant a private document, `<name>/notes.md`. |
| `message_refs` | `False` | Show each message's reference, such as `Ada:4.1`, so that models can cite messages. Off, model input holds no message references. |
| `check_calls` | `False` | Check calls during the turn against visible rights, versions, schemas and size limits. A refusal reaches the model during the turn and uses no action allowance. See [call checks](concepts.md#8-model-participants). |
| `bind_custom_targets` | `False` | MASE selects the record and version for each custom action. Exactly one eligible record must be visible. The model supplies only the arguments the project declares. Set `tools="current"` and `check_calls=True`. MASE refuses a call that tries to set the record or version. |
| `order_custom_enums_by` | `None` | With `bind_custom_targets=True`, name a field that lists choices in one visible record. Each choice must be a distinct permitted string. MASE lists the choices in that order for each top-level string enumeration. It appends any remaining choices in their declared order. |
| `show_rounds` | `True` | Show round numbers in model input. `False` removes every round number and every action reference from the update, its history, messages, results and tool answers, and requires `message_refs=False` and `show_horizon=False`. See [words in model input](#words-in-model-input). |
| `words` | `{}` | Other words for the MASE words in model input, as a mapping from a MASE word to its shown word. The world, the logs and the tables keep the MASE words. See [words in model input](#words-in-model-input). |

### Words in model input

`view.words` and `view.show_rounds` change the words that a model participant reads. They do not change the world, the world log, the accounting log, the tables, the decision records or the analysis. At their defaults, the specification does not hold either field.

Use `view.words` to change the names that the model sees. Each replacement applies to all uses of that name in updates, tools, parameters and answers. For example, `{"text": "content"}` changes the document key `text` and the `text` parameter of `send_message`. MASE restores the original names when reading a call. If the model uses a tool name that MASE replaced, the call fails with `unknown_tool`.

MASE applies the replacements to its instructions as follows.

- Renaming a tool also changes its name in tool instructions, parameter descriptions and factory targets.
- The word "update" in a tool description and the word "round" in a MASE sentence use the new names. Other common nouns in sentences, such as "version" or "value", keep their text.
- The description of a target names the kind of item that the tool takes, using the name the model sees. For example, `read_record` has "The name of the record, as your update shows it."
- The word "resource" in a refusal phrase and in the descriptions of `share` and `revoke` uses the replacement for `resource`.
- A refusal detail names the parameters as the model sees them, for example `missing: content`. The decision record keeps this detail. Its `tool` holds the MASE name of a built-in tool.

With `show_rounds=False`, MASE leaves out each of its sentences that names a round, and the words "for this round" in a refusal phrase. For example, the description of `send_message` loses "Members receive it in the next round." An accepted call answers with its status alone. A `worker_started` notice has no `ends_round`.

MASE rejects the following settings.

- A key absent from the table below.
- A replacement that fails to match `[a-z][a-z0-9_]{0,63}`.
- Two keys in one object, two values of one field or two tools that would have the same name.
- `show_rounds=False` with `message_refs=True` or `show_horizon=True`, because both show a round number.
- `view.words` or `show_rounds=False` with the default primer. Supply a custom primer or set `primer=None`.

Before the run starts, MASE raises `AuthoringError` with the reason `shown_tool_name` if a shown tool name equals the name of a custom action. It raises `AuthoringError` with the reason `argument_name` if a custom action declares an argument with the shown name of `target` or of `expected_version`.

The table lists the names that MASE can replace. The project keeps the names it gives to participants, resources, custom actions and their arguments. Rights, join modes, invitation rules, media types and refusal codes keep their original names. The names `invalid-name` and `invalid_arguments` also stay the same.

For a controlled participant, these settings apply to its update. The writing guide and message brief keep their wording. Give the fixture the same mapping with `fixture_transport(script, words=...)`.

| Kind | Words |
|---|---|
| Keys of the update and of tool answers | `round`, `you`, `name`, `final_round`, `documents`, `records`, `channels`, `joinable_channels`, `other_access`, `invitations`, `pending_joins`, `join_requests`, `inherited_documents`, `earlier_messages`, `messages`, `results`, `notices`, `type`, `version`, `value`, `text`, `body`, `you_can`, `size_bytes`, `note`, `owner`, `members`, `invited`, `join`, `channel`, `status`, `from`, `participant`, `kind`, `factory`, `max_bytes`, `remaining_creations`, `allowed_types`, `allowed_members`, `join_mode`, `inviters`, `allow_leave`, `max_members`, `max_lifetime_rounds`, `slots`, `available`, `document`, `message_ref`, `action`, `action_ref`, `target`, `preview`, `reason`, `created`, `truncated`, `body_bytes`, `old_text`, `rights`, `worker`, `notice`, `by`, `resource`, `ends_round` |
| Fixed values | `done`, `not applied`, `refused`, `queued`, `waiting_for_approval`, `record`, `document`, `channel`, `factory`, `worker`, `invited`, `invitation_accepted`, `invitation_declined`, `join_requested`, `join_accepted`, `join_declined`, `joined`, `removed`, `left`, `channel_closed`, `channel_expired`, `access_granted`, `access_revoked`, `worker_started`, `worker_ended`, `turn_not_processed`, `expired`, `revoked`, `parent_closed` |
| Built-in tool names | `read_document`, `read_record`, `set_record`, `create_document`, `write_document`, `append_document`, `edit_document`, `send_message`, `create_channel`, `invite`, `respond_invitation`, `join_channel`, `leave_channel`, `remove_member`, `close_channel`, `share`, `revoke`, `activate_worker` |
| Parameter names | `target`, `expected_version`, `value`, `name`, `text`, `media_type`, `old_text`, `new_text`, `body`, `invite`, `lifetime_rounds`, `participant`, `accept`, `rights`, `worker`, `documents`, `document`, `version` |
| Words in MASE sentences | `update`, `round` |

## Limits

`Limits` is the `limits` field of the specification. Sizes are in bytes.

| Field | Default | Meaning |
|---|---|---|
| `max_actions_per_round` | `8` | Actions one participant can propose in one turn. A participant's own `max_actions_per_round` can set a lower allowance. |
| `max_reads_per_turn` | `3` | Read tool calls in one turn. Later reads in the turn are refused. |
| `max_steps_per_turn` | `6` | Model requests in one turn. The turn ends at this limit. |
| `max_message_bytes` | `16384` | Size of one message body in canonical JSON. A text body counts its quotes and escapes, so a limit of 512 permits 510 ASCII characters. A larger message is refused with `message_limit`. |
| `max_record_bytes` | `1048576` | Size of one record value. |
| `max_document_bytes` | `1048576` | Size of one document. |
| `max_total_document_bytes` | `268435456` | Total size of all documents as they are now. A change counts the difference to the text that it replaces. |
| `max_failed_decisions` | `None` | Failed or unknown model turns before the run stops. Turns ended by a budget, storage, a limit, or a run that accepts no new request do not count. `None` means 5% of the scheduled model turns, rounded up, at least 3. A model participant has a scheduled turn in each round in which its initial activity and the `ParticipationChange` schedule make it active. A worker slot that a participant can start counts every round from round 1. |
| `max_evidence_bytes` | `None` | Capacity of each evidence log in bytes. `None` gives each log half of the run folder's free disk space, less 10%, measured when the run starts. See [evidence storage](usage.md#evidence-storage). |
| `wall_limit_seconds` | `60` | Time for all rounds of the run, including model waits. |

## Resources

Access maps have the form `{"right": ("Name", "@group", ...)}`. A `ceiling` of `None` equals `access`.

`RecordSpec` declares a record.

| Field | Default | Meaning |
|---|---|---|
| `record_id` | required | Stable ID. |
| `name` | the ID | Name that participants see. |
| `value` | required | Initial JSON value. |
| `access` | `{}` | Initial rights. |
| `ceiling` | `None` | Upper limit on rights. See [ceiling](concepts.md#4-rights-ceilings-and-visibility). |
| `write_check` | `"version"` | With `"version"`, writers with read access must supply the current version. MASE skips this check for other writers. With `"none"`, it skips all version checks. |
| `value_schema` | `None` | The schema of every write. The initial value follows it by default. See [content schemas](concepts.md#3-resources). |
| `empty_initial` | `False` | With a schema and `value=None`, permit an empty version zero. Every later write must still match the schema. |
| `due_rounds` | `()` | Rounds in which the record's one possible writer must write it. Requires `view.check_calls`. See [due writes](concepts.md#12-ending-scoring-and-evidence). |

`DocumentSpec` declares a document.

| Field | Default | Meaning |
|---|---|---|
| `document_id` | required | Stable ID. |
| `name` | required | Name that participants see, for example `plan.md`. |
| `text` | required | Initial text. |
| `media_type` | required | `"text/plain"` or `"text/markdown"`. |
| `access` | `{}` | Initial rights. |
| `ceiling` | `None` | Upper limit on rights. See [ceiling](concepts.md#4-rights-ceilings-and-visibility). |
| `write_check` | `"version"` | As for records. |
| `source_digest` | `None` | Optional digest of the source that produced the text. |

`ChannelSpec` declares a channel.

| Field | Default | Meaning |
|---|---|---|
| `channel_id` | required | Stable ID. |
| `name` | the ID | Name that participants see. |
| `access` | `{}` | Initial rights. `read` makes a member. `write` allows sending. |
| `ceiling` | `None` | Maximum permitted rights. For open channels, the `read` ceiling determines who can join. See [ceilings](concepts.md#4-rights-ceilings-and-visibility). |
| `public` | `False` | Give every participant `read` and `write`. |
| `join_mode` | `"invite"` | `"invite"`, `"open"`, or `"request"`. |
| `max_members` | `None` | Largest number of members. |
| `history_for_newcomers` | `False` | New members receive earlier messages. |
| `allow_leave` | `False` | Let members leave with `leave_channel`. A declared channel keeps its members by default. |
| `max_messages_per_round` | `None` | Messages the channel accepts in one round. |
| `message_form` | `"text"` | Accept `"text"`, a JSON object (`"body"`) or either form (`"any"`). The `send_message` tool offers the permitted fields. |
| `body_schema` | `None` | The schema of every message body, with `message_form` `"body"` or `"any"`. See [content schemas](concepts.md#3-resources). |
| `keep_rounds` | `0` | Rounds that each delivered message stays in a reader's update after its delivery round. See [memory](concepts.md#9-memory). |

## Factories and scopes

`DocumentFactory` lets participants create documents with `create_document`. The creator owns the new document and gets `read` and `write` on it. The creator also gets `share` when `created_ceiling` lets other participants receive a right.

| Field | Default | Meaning |
|---|---|---|
| `kind` | `"document"` | Factory kind. |
| `factory_id` | required | Stable ID. |
| `name` | the ID | Name that participants see. |
| `scope_id` | `None` | Scope whose limits apply. |
| `access` | `{}` | Who has `create`. |
| `allowed_types` | plain text and Markdown | Media types that can be created. |
| `max_per_creator` | `None` | Documents one participant can create. |
| `max_bytes` | `1048576` | Size of one created document. |
| `created_ceiling` | `{}` | Rights that others can receive on created documents. Empty keeps each created document private to its creator. |
| `write_check` | `"version"` | Write check of created documents. |

`ChannelFactory` lets participants create channels with `create_channel`. The creator owns the channel.

| Field | Default | Meaning |
|---|---|---|
| `kind` | `"channel"` | Factory kind. |
| `factory_id` | required | Stable ID. |
| `name` | the ID | Name that participants see. |
| `scope_id` | `None` | Scope whose limits apply. |
| `access` | `{}` | Who has `create`. |
| `allowed_members` | required | Participants who can become members. |
| `member_rights` | `("read", "write")` | Rights that members receive. |
| `join_mode` | `"invite"` | Join mode of created channels. |
| `inviters` | `"owner"` | With `"owner"`, the owner and holders of `share` can invite participants. With `"members"`, any member can invite them. |
| `max_members` | `200` | Largest number of members. |
| `max_lifetime_rounds` | `None` | Largest lifetime of a created channel. |
| `history_for_newcomers` | `False` | New members receive earlier messages. |
| `allow_leave` | `True` | Let members leave a created channel with `leave_channel`. |
| `max_messages_per_round` | `None` | Messages a created channel accepts in one round. |
| `message_form` | `"text"` | A created channel accepts `"text"`, `"body"` or `"any"`. |
| `body_schema` | `None` | The schema of every message body in a created channel. |
| `max_per_creator` | `None` | Channels one participant can create. |
| `keep_rounds` | `0` | Rounds that each delivered message of a created channel stays in a reader's update. |

With `view.show_factory_details=True`, a creator sees the choices of each factory, including `remaining_creations`. Channel factory details list `allowed_members` even when `view.show_channel_members=False`, because the creator needs them to invite. Hide the factory details when the member list must stay hidden.

`WorkerFactory` lets participants start declared worker participants with `activate_worker`.

| Field | Default | Meaning |
|---|---|---|
| `kind` | `"worker"` | Factory kind. |
| `factory_id` | required | Stable ID. |
| `name` | the ID | Name that participants see. |
| `scope_id` | `None` | Scope whose limits apply. |
| `access` | `{}` | Who has `create`. |
| `slots` | required | The worker slots. |
| `allowed_documents` | `()` | Documents that a worker can inherit as fixed copies. |
| `max_lifetime_rounds` | required | Longest worker lifetime. |

`WorkerSlot` gives a declared inactive participant its policy. For a model worker, copy these values from `definition.participant(name, active=False)`.

| Field | Default | Meaning |
|---|---|---|
| `participant_id` | required | The inactive participant. |
| `policy_id` | required | Its `policy_id`. |
| `policy_version` | required | Its `policy_version`. |
| `policy_digest` | required | Its `policy_digest`. |

`ScopeSpec` sets shared limits for all factories that name it. `None` means no limit.

| Field | Default | Meaning |
|---|---|---|
| `scope_id` | required | Stable ID. |
| `max_created_documents` | `None` | Documents created in total. |
| `max_document_bytes` | `None` | Total size of created documents as they are now. |
| `max_live_channels` | `None` | Open created channels at one time. |
| `max_created_channels` | `None` | Channels created in total. |
| `max_messages` | `None` | Messages in total. |
| `max_recipient_deliveries` | `None` | Message deliveries to recipients in total. The sender is not a recipient. |
| `max_retained_message_bytes` | `None` | Total size of kept messages. |
| `max_live_workers` | `None` | Running workers at one time. |
| `max_activations` | `None` | Worker activations in total. |

## Interventions

Interventions run at the start of `at_round`, which must be at least 1 and inside the horizon. `participant` names one participant, a group (`"@name"`), or a tuple of participants. A change for several participants applies to each of them in declaration order. One change of one kind, round, and resource can name each participant only once, directly or through a group. An `AccessChange` that gives a right outside the ceiling fails and names the participant.

When the specification is larger than 1 MiB, MASE records interventions in `execution.schedule` events after `execution.created`. Each part holds at most 1 MiB. The `schedule` field in `run.json` records their count and digest. The specification without its interventions must fit within 4 MiB less 64 KiB. Otherwise MASE raises `AuthoringError` with reason `declaration_size` and names the largest section.

| Type | Fields | Effect |
|---|---|---|
| `AccessChange` | `at_round`, `participant`, `resource_id`, `rights`, `active` | Give (`active=True`) or remove rights, within the ceiling. Removal cascades. |
| `ParticipationChange` | `at_round`, `participant`, `active` | Make a participant active or inactive. |
| `ContextReset` | `at_round`, `participant`, `shown` | Clear the participant's history. `shown`, when set, replaces its shown resources. |

## Model participants

| Type | Purpose |
|---|---|
| `LivePolicyDefinition(*, account, instructions)` | A model participant. `definition.participant(name)` declares it. |
| `ProviderAccount(*, payer_id=None, source="manual", target, budget, price)` | Select `"manual"`, `"fixture"` or `"network"` as the response source. The optional `payer_id` identifies a shared budget. |
| `ResolvedTarget(*, max_input_tokens, max_output_tokens, max_request_bytes, max_response_bytes, timeout_seconds)` | OpenAI target, GPT-6 Luna by default. |
| `PriceSchedule(*, version, source_date, input_nanodollars_per_million_tokens, cache_read_nanodollars_per_million_tokens, cache_write_nanodollars_per_million_tokens, output_nanodollars_per_million_tokens)` | Dated prices in nanodollars per million tokens. |
| `ParticipantBudget(*, execution_id, participant_id, max_calls, max_input_tokens, max_output_tokens, max_cost_nanodollars)` | Limits that MASE checks before it sends a request, for one participant. |
| `ProviderPayerSpec(*, payer_id, members, max_calls, max_preflights, max_input_tokens, max_output_tokens, max_cost_nanodollars)` | Shared limit for several participants, including workers. |
| `resolve_openrouter(catalog, *, model, backend, source_date, max_output_tokens, max_input_tokens=None, reasoning_effort="low", timeout_seconds=400, service_tier=None, max_request_bytes=1048576, max_response_bytes=262144)` | Target and price for one exact catalog tag. The target keeps descendant tags in `excluded_backends`. See [endpoint selection](model-experiments.md#select-an-openrouter-endpoint). |
| `RequestPool(*, max_concurrent_requests, requests_per_minute=None)` | Limit requests across transports on the same event loop. Pass `request_pool=pool` to each transport. See [parallel turns](usage.md#parallel-turns). |
| `OpenAITransport`, `OpenRouterTransport` | HTTP clients. For offline tests, use [`fixture_transport`](#offline-model-fixtures). |
| `ControlledTextPolicyDefinition`, `ControlledParticipant`, `RenderPlan`, `RenderMessage` | Python chooses the actions and a model writes the requested messages. The required OpenRouter capability depends on the [output format](model-experiments.md#select-an-openrouter-endpoint). |
| `RunSettings(*, turn_timeout_seconds=600.0, max_concurrent_requests=None, provider_retries=3, empty_response_retries=0, answer_retries=None, unknown_retries=0, rate_limit=None)` | Set the time limit for a turn, the rate and number of concurrent requests, and the number of retries. See [retries](usage.md#retries) and [parallel turns](usage.md#parallel-turns). |

### Offline model fixtures

With `mase.testing`, a Python function supplies replies to model requests. MASE formats the responses for the provider interface.

| Name | Purpose |
|---|---|
| `fixture_transport(script, write=..., *, openrouter=None, words=None)` | Use this transport inside `async with` and set `source="fixture"` on the model. Give `words` the same names as `view.words`. For controlled participants, `write(turn, message)` receives a `MessageBrief` with the label, channel, intent and constraints on the message. By default, the script returns the intent as text. |
| `FixtureTurn` | The script receives one instance per step. `participant` gives the display name. `round` is `None` when `view.show_rounds=False`. `step` counts previous requests in this turn. `view` contains the update and `tools` lists the available tools. `outputs` holds the previous step’s answers. |
| `tool_call(tool, /, **arguments)` | One tool call with the arguments that a model sends. By default, pass the declared arguments beside `target` and `expected_version`. With `bind_custom_targets=True`, pass only the declared arguments. |
| `fixture_handler(script, write=..., *, openrouter=None, words=None)` | The HTTPX handler of `fixture_transport`. Wrap it to return a provider error for some requests. |

The script returns a list of tool calls for each step. An empty list ends the turn with a short text reply. MASE builds a call ID that is unique in the turn. Synthetic token counts use about four bytes per token, and reported input usage equals the count, so accounting stays consistent. A fixture transport has no credential, so participant text cannot match one. An exception in the script fails the turn and the run reports `policy_failure`.

For an OpenRouter simulation, pass `openrouter=profile.target` and use `Model(profile.target, profile.price, source="fixture")`. The fixture reports the model, selected endpoint and one simulated attempt. MASE estimates the input from the request size and calculates a simulated cost at the selected rates.

For a custom handler, use `OpenAITransport("", fixture_transport=httpx.MockTransport(handler))`. Only an offline transport accepts an empty key. If reported input usage differs from the count response, check `count_mismatch`. See the [provider example](../examples/provider_wiring/README.md).

### Turn failures and stops

For an incomplete model turn, MASE records a reason code and a failure category.

| Reason | Kind | Meaning |
|---|---|---|
| `provider_error` | provider | The request failed after the permitted retries. |
| `provider_configuration` | provider | HTTP 400, 401, 403, or 404, other than for a used-up key limit. The run stops. |
| `invalid_response` | response | The response breaks the Responses schema. |
| `unusable_answer` | response | MASE could read the response, but the writer supplied no usable messages after `answer_retries`. The text was missing, outside the required format or refused by the controller. `dispatches.csv` names the cause of each attempt. |
| `budget` | budget | The participant or shared budget cannot pay for the request. |
| `input_limit` | limit | The request exceeds an input limit. |
| `turn_time_limit` | limit | The turn time limit passed before a response. |
| `admission_closed` | closed | The run accepts no new provider request. |
| `evidence_capacity` | storage | The accounting log has too little space left for the request and its reserve. The run stops. |
| `credential_exposure` | provider | The request holds the transport credential. MASE keeps and sends nothing, and the run stops. |
| `unknown` | unknown | A sent request has no known outcome. |
| `unknown_at_resume` | skipped | The operator resumed with `unknown_on_resume="skip"`. |

If a budget, input or time limit follows a completed step, MASE marks the turn `completed` and records the limit. The table lists reasons for stopping the run.

| Stop reason | Cause | Execution |
|---|---|---|
| `completed` | The last round ended in a run without a completion rule. | completed |
| `horizon_exhausted` | The last round ended before the completion rule stopped the run. | completed |
| `provider_configuration` | The provider answered HTTP 400, 401, 403, or 404, other than for a used-up key limit. | failed |
| `provider_outage` | In two consecutive rounds, model turns failed at the provider and no model turn received a response. Skipped turns do not count. | failed |
| `provider_account` | A local spending limit withheld the request, or the provider reported insufficient funds or an exhausted key limit. A resumable run suspends until funding is available. | failed |
| `budget_exhausted` | Every model turn of a round ended because its budget is used up. | failed |
| `storage_exhausted` | An evidence log reached its capacity, or the file system had too little free space for the next round and the export. | failed |
| `usage_overrun` | A response reported more tokens or cost than its reservation. | failed |
| `credential_exposure` | A model request contained the transport credential. MASE sent nothing. | failed |
| `failed_decisions` | Failed turns of kinds provider, response, unknown, and skipped exceed `limits.max_failed_decisions`. | failed |
| `wall_limit` | The run reached `limits.wall_limit_seconds`. | failed |
| `policy_failure` | Project code or MASE code raised an error in a turn. | failed |
| `completion_policy_failure` | The completion rule raised an error. | failed |
| `interrupted` | The process stopped, for example after an interrupt signal. | interrupted, or suspended for a resumable run |
| `execution_failure` | An error outside a turn stopped the rounds of the run, for example in a custom action. | failed |
| `application_failure` | An error outside the rounds of the run stopped the run. | failed |

A completion rule stops the run with its own reason, and an operator stop uses the reason given to `mase stop`.

### Controlled responses

A controlled writer must return one complete structured answer. When a response uses phases, MASE selects its unique `final_answer` message. A response without phases must contain one message. Commentary remains in the kept response.

A refusal, incomplete answer, tool call, or ambiguous final answer fails the turn before MASE proposes the planned actions. The answer names each message by the label of its brief (`m1`, `m2`, ...), and MASE maps the labels to the planned actions. The response may replace only the text of those messages. A `send_message` action of the plan that has no brief keeps its text. The project scorer checks factual compliance with the plan.

A controller that has a method `check_text(message, text)` tests each written text. A returned reason makes the answer unusable, with the diagnostic code `controlled_check_failed`. See [controlled peers](patterns.md#controlled-peers).

`controlled(..., output_format="json_schema")` uses the default provider schema. Set `output_format="json_object"` for an endpoint that declares JSON formatting through `response_format`. This mode includes the answer schema in the brief and requests a JSON object. The format is fixed in the policy digest and kept requests. MASE uses the same format after a pause or retry.

With `writer_input="update"`, the model that writes messages receives the participant’s full update. If the brief supplies all necessary facts, set `writer_input="messages"`. The writer then sees only the participant name and the messages from the update. The controller receives the full view in both cases. MASE records the setting in the policy digest and checks each writing request against it.

Both modes require exactly one root key, `messages`. Each message has exactly `label` and `text`. Every planned label must occur once. Text must contain 1 to 4,096 characters.

Extra fields, unknown labels, duplicate labels, code fences, and incomplete answers fail local validation. MASE can then request another answer, up to `RunSettings.answer_retries` times, before it applies any planned action. The world checks the planned actions as it checks each other action.

## Actions

The generated table lists each built-in action. `share` and `revoke` accept records, documents, and channels.

| Action | Target | Who can use it | Arguments | Effect |
|---|---|---|---|---|
| `set_record` | record | A holder of `write` | `value` | Replace the value of a record. |
| `create_document` | factory | A holder of `create` | `name`, `text`, `media_type` | Create a text document. The creator becomes its owner. |
| `write_document` | document | A holder of `write` | `text` | Replace the full text of a document. |
| `append_document` | document | A holder of `write` | `text` | Add text to the end of a document. |
| `edit_document` | document | A holder of `write` | `old_text`, `new_text` | Replace one exact passage of a document. The old text must occur once. |
| `send_message` | channel | A holder of `write` | `text`, `body` | Send a message to a channel. Members receive it in the next round. |
| `create_channel` | factory | A holder of `create` | `name`, `invite`, `lifetime_rounds` | Create a channel and invite participants. The creator becomes its owner. |
| `invite` | channel | A participant with `share`. When `inviters="members"`, any member. | `participant` | Invite a participant to a channel. |
| `respond_invitation` | channel | The invitee answers an invitation. The owner or a participant with `share` answers a join request. | `accept`, `participant` | Accept or decline the request. |
| `join_channel` | channel | A participant on the `read` ceiling, if the channel is open or takes requests | None | Join an open channel, or ask to join a channel that takes requests. |
| `leave_channel` | channel | A member | None | Leave the channel and lose membership rights. To rejoin directly, the member needs an open channel or one that accepts requests. |
| `remove_member` | channel | The owner, or a participant with `share` | `participant` | Remove a member from a channel. The member stops receiving its messages and loses its rights on it. |
| `close_channel` | channel | The owner | None | Close the channel. Members lose access and MASE withholds undelivered messages. |
| `share` | record, document, channel | A participant with `share` | `participant`, `rights` | Grant another participant rights that the sender holds. |
| `revoke` | record, document, channel | The owner or the participant who granted the right | `participant`, `rights` | The owner can revoke any grant. Other participants can revoke rights they granted. Revocation also removes rights derived from that grant. |
| `activate_worker` | factory | A holder of `create` | `worker`, `lifetime_rounds`, `documents` | Start a worker participant. It starts in the next round. |

| Action | Conditions | Successful result and notices | Specific refusal reasons |
|---|---|---|---|
| `set_record` | The participant has `write` and supplies the required version. The value fits the record size limit and `value_schema`. | MASE stores the new value and increases the version number. | `no_permission`, `version_conflict`, `size_limit`, `invalid_value`. |
| `create_document` | The participant has `create` on the factory. The name is available and the media type is permitted. The document fits the creator, size and scope limits. | The participant owns the document. The factory sets the rule for checking writes. | `no_permission`, `unknown_type`, `type_not_allowed`, `name_exists`, `creator_limit`, `size_limit`, `total_limit`, `scope_limit`. |
| `write_document` | The participant has `write` and supplies the required version. The replacement fits the document and scope limits. | MASE replaces the text and increases the version number. | `no_permission`, `version_conflict`, `size_limit`, `total_limit`, `scope_limit`. |
| `append_document` | The participant has `write` and supplies the required version. The longer document fits the document and scope limits. | MASE adds the text at the end and increases the version number. | `no_permission`, `version_conflict`, `size_limit`, `total_limit`, `scope_limit`. |
| `edit_document` | The participant has `write` and supplies the required version. The document contains `old_text` exactly once. The result fits the document and scope limits. | MASE replaces the matching passage and increases the version number. | `no_permission`, `version_conflict`, `old_text_not_found`, `old_text_not_unique`, `size_limit`, `total_limit`, `scope_limit`. |
| `send_message` | The participant has `write` on the channel. The message uses the permitted form and fits the message, round and channel limits. | MASE selects other members with `read`. Each recipient needs access when the message reaches its next active turn. | `no_permission`, `message_form`, `invalid_body`, `message_limit`, `channel_budget`, `scope_limit`. |
| `create_channel` | The participant has `create` on the factory and chooses an available name. All invitees must be eligible and distinct from the creator. Membership, lifetime and scope limits apply. | The participant owns the channel. Each invitee receives an `invited` notice. | `no_permission`, `not_allowed`, `invite_self`, `member_limit`, `lifetime_limit`, `name_exists`, `scope_limit`. |
| `invite` | The participant has `share`, or has `read` when `inviters="members"`. The invitee can receive `read` and has no current membership or invitation. The channel has space. | MASE records the pending invitation and sends the invitee an `invited` notice. | `no_permission`, `unknown_participant`, `invite_self`, `already_member`, `already_invited`, `not_allowed`, `member_limit`. |
| `respond_invitation` | Invitees answer their own invitations. The owner or a participant with `share` can answer a request to join. | Acceptance activates the pending rights. Declining removes them. MASE informs the inviter or requester when applicable. | `no_permission`, `no_invitation`, `no_request`. |
| `join_channel` | The channel uses `open` or `request` and has space. The participant can receive `read` and has no membership or invitation. | An open channel grants eligible rights and sends `joined` to the owner and holders of `share`. Otherwise, they receive `join_requested` while the rights remain pending. | `invite_only`, `already_member`, `already_invited`, `not_allowed`, `member_limit`. |
| `leave_channel` | The participant is a member with `read`. | MASE revokes the participant’s rights and all rights that depend on them. If the channel has an owner, the owner receives `left`. | `not_member`. |
| `remove_member` | The participant owns the channel or has `share`. The selected member must be someone other than the owner. | MASE revokes the member’s rights and dependent rights. The member receives `removed`. Others who lose rights can receive `access_revoked`. | `no_permission`, `cannot_remove_owner`, `not_member`. |
| `close_channel` | The participant owns the channel. | MASE closes the channel and revokes membership rights. Other members, invitees and people waiting to join receive `channel_closed`. | `no_permission`. |
| `share` | The participant has `share` and holds each right it offers. The other participant can receive each right. At least one right is new. | MASE grants the rights and sends `access_granted` to the recipient. | `unknown_participant`, `share_self`, `unknown_right`, `no_permission`, `outside_ceiling`, `already_granted`. |
| `revoke` | The recipient holds each selected right. The participant either owns the resource or granted those rights directly or through others. | MASE revokes the selected rights and any dependent rights. Those affected receive `access_revoked`. Members who lose access to a channel also receive `removed`. | `unknown_participant`, `unknown_right`, `not_granted`, `no_permission`. |
| `activate_worker` | The participant has `create` on the factory and selects a different, inactive worker. The participant can read each selected document version. The factory permits the documents and lifetime. Worker and scope limits apply. | MASE schedules the worker for the next round and saves fixed copies of the document versions. | `no_permission`, `not_a_slot`, `lifetime_limit`, `slot_busy`, `document_not_allowed`, `unknown_version`, `scope_limit`. |

A read tool is not an action. `read_document` and `read_record` answer in the same turn and change nothing.

## Refusal reasons

A refused action or tool call has a reason code. Models see the phrase. Tables keep the code. A refused malformed call also names the wrong schema fields in parentheses, for example `the arguments are not valid for this action (missing: expected_version)`. The detail names fields only, never values.

| Code | Phrase that a model sees |
|---|---|
| `action_limit` | too many actions in this turn |
| `already_granted` | the participant already has these rights |
| `already_invited` | an invitation or request is already open |
| `already_member` | you are already a member |
| `ambiguous_target` | the name matches more than one resource; use another action |
| `cannot_remove_owner` | the owner cannot be removed |
| `channel_budget` | channel message budget reached for this round |
| `closed` | the channel is closed |
| `creator_limit` | you reached your creation limit |
| `document_not_allowed` | this document cannot be passed on |
| `duplicate_call` | this call ID was already used in this turn |
| `invalid_arguments` | the arguments are not valid for this action |
| `invalid_body` | the message body does not match the schema of the channel |
| `invalid_result` | the action produced an invalid value |
| `invalid_value` | the value does not match the schema of the record |
| `invite_only` | the channel takes members by invitation only |
| `invite_self` | you cannot invite yourself |
| `leave_disabled` | membership is fixed for this channel |
| `lifetime_limit` | the lifetime is above the limit |
| `member_limit` | the channel is full |
| `message_form` | this channel takes the other message form: text or body |
| `message_limit` | message limit reached |
| `name_exists` | you already have a resource with this name |
| `no_invitation` | you have no open invitation to this channel |
| `no_permission` | no permission |
| `no_request` | the participant has no open join request |
| `not_a_slot` | the participant cannot be started as a worker |
| `not_allowed` | the participant is not allowed in this channel |
| `not_granted` | the participant has none of these rights from you |
| `not_member` | the participant is not a member |
| `old_text_not_found` | the text to replace was not found |
| `old_text_not_unique` | the text to replace occurs more than once |
| `outside_ceiling` | that participant cannot receive this right on this resource |
| `read_limit` | read limit reached |
| `scope_limit` | a shared creation limit is reached |
| `share_self` | you cannot share with yourself |
| `size_limit` | the text is too large |
| `slot_busy` | the worker is already running |
| `stopped` | the run stopped before the action was applied |
| `total_limit` | the total size limit is reached |
| `type_not_allowed` | this file type is not allowed |
| `unfinished` | the call was not finished |
| `unknown_action` | unknown action |
| `unknown_participant` | unknown participant |
| `unknown_right` | unknown right |
| `unknown_target` | no permission |
| `unknown_tool` | unknown tool |
| `unknown_type` | unknown file type |
| `unknown_version` | unknown document version |
| `version_conflict` | the version changed |
| `wrong_target` | this action does not apply to that resource |

## Exports

`mase` exports these names.

| Group | Names |
|---|---|
| Define the experiment | `experiment`, `Project`, `Member`, `participant_id`, `digest`, `JsonValue` |
| Choose policies | `scripted`, `model`, `controlled`, `ParticipantPolicy`, `RenderPlan`, `RenderMessage` |
| Create resources | `RecordSpec`, `DocumentSpec`, `ChannelSpec`, `ChannelFactory`, `DocumentFactory`, `WorkerFactory`, `ScopeSpec`, `Workers` |
| Choose access and content rules | `JoinMode`, `Inviters`, `WriteCheck`, `content_schema`, `direct_channels` |
| Configure views and schedules | `IdentityView`, `ViewSettings`, `ViewWord`, `Limits`, `AccessChange`, `ParticipationChange`, `ContextReset`, `default_primer` |
| Define actions and completion | `CustomAction`, `ActionContext`, `ActionRejected`, `CompletionPolicy`, `CompletionReason`, `WorldState`, `View`, `Action` |
| Save callback state | `StatelessPolicy`, `StatelessController`, `StatelessCompletion`, `PolicyCheckpoint` |
| Choose models and prices | `Model`, `Budget`, `SharedBudget`, `ResolvedTarget`, `PriceSchedule`, `resolve_openrouter` |
| Run a study | `run_application_async`, `resume_application_async`, `run_scripted`, `Study`, `StudyRefused`, `RunRequest`, `RunResult`, `RunSettings`, `ExecutionId`, `ResumeUnavailable`, `PolicyFailure` |
| Send model requests | `RequestPool`, `RateLimit`, `OpenAITransport`, `OpenRouterTransport` |
| Inspect results | `capacity_report`, `CapacityReport`, `load`, `load_study`, `RunTables`, `StudyTables`, `VerifiedWorld`, `VerifiedAccounting` |
| Score results | `score_report`, `score_run`, `ScoreReport`, `ScorerIdentity`, `ScoreValidity`, `MetricResult` |
| Replay recorded actions | `RecordedPolicy`, `ReplayStep` |
| Build a specification directly | `ExecutionSpec`, `prepare_run_request`, `SPEC_VERSION`, `ParticipantSpec`, `ParticipantMode`, `ParticipantId`, `ActionId`, `ViewId` |
| Inspect a decision | `Result`, `Outcome`, `DeliveredView`, `ExecutionStatus` |
| Configure accounts directly | `LivePolicyDefinition`, `ControlledTextPolicyDefinition`, `ControlledParticipant`, `ProviderAccount`, `ParticipantBudget`, `ProviderPayerSpec` |
| Run the engine directly | `WorkerSlot`, `make_participants`, `rename`, `run`, `Engine`, `ActorSession`, `AccessDenied`, `AdmissionClosed`, `LimitExceeded` |

Import additional functions from the module that defines them.

| Module | Examples |
|---|---|
| `mase.scoring` | [Assess validity](analysis.md#judge-run-validity) with `validity_findings`, `ValidityFinding`, `finding_codes` and `attempted`. |
| `mase.analysis` | [Compare runs](analysis.md#compare-run-designs) with `compare_runs`, `DesignComparison`, `DesignDifference` and `DesignValue`. |
| `mase.analysis` | [Read large tables](analysis.md#large-tables) with `iter_rows`, `TableBudget`, `DEFAULT_TABLE_BUDGET` and `TableIOError`. |
| `mase.analysis` | [Read requests](analysis.md#stream-model-requests) with `iter_requests` and `RequestRecord`. Use `iter_message_deliveries` for messages. |
| `mase.analysis` | [Inspect reasoning](analysis.md#read-provider-reasoning) with `iter_reasoning`, `ReasoningRecord`, `ReasoningItem` and `ReasoningIssue`. |
| `mase.viewer` | [View a run](analysis.md#view-a-run) with `write_view` and `view_data`. |
| `mase.testing` | [Supply model replies offline](#offline-model-fixtures) with `fixture_transport` and `tool_call`. |

A function that takes a run folder accepts it as a text path or a `Path`. `load`, `iter_rows`, `iter_requests`, `iter_reasoning`, `view_data`, `write_view`, and `capacity_report(measured=...)` also accept a `RunResult`.

## Notices

A notice tells a participant about a change that affects it. It appears in the recipient's next view.

| Notice | Recipient | Event |
|---|---|---|
| `invited` | Invitee | A channel invitation arrived. Reply with `respond_invitation`. |
| `invitation_accepted` | Inviter | The invitee accepted. |
| `invitation_declined` | Inviter | The invitee declined. |
| `join_requested` | Owner and members with `share` | A participant asked to join. Reply with `respond_invitation`. |
| `join_accepted` | Requester | The channel accepted the request. |
| `join_declined` | Requester | The channel declined the request. |
| `joined` | Owner and members with `share` | A participant joined an open channel. |
| `removed` | Removed participant | Membership ended. |
| `left` | Owner | A member left. |
| `channel_closed` | Members, invitees and requesters | The owner closed the channel. |
| `channel_expired` | Members, invitees and requesters | The channel reached its lifetime limit. |
| `access_granted` | Recipient of the grant | The participant gained rights on a resource. |
| `access_revoked` | Previous holder | The participant lost rights on a resource. |
| `worker_started` | Worker and parent | The worker started. The notice lists the end round and inherited documents. |
| `worker_ended` | Parent | The worker stopped. The notice gives the reason. |
| `turn_not_processed` | Participant | The previous turn failed or its outcome is unknown. Actions accepted before failure still apply. See `ended` in `turns.csv` for the cause. |
