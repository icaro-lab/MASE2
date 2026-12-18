# Architecture

The project defines the experiment and the scoring rules. MASE runs the world locally, records the events and checks the evidence. The [rules of a round](concepts.md#1-the-world-runs-in-rounds) explain when participants can observe an action’s effects.

## Responsibilities of the modules

Paths in this table start at [`src/mase/`](../src/mase).

| Module | Responsibility |
|---|---|
| `experiment`, `schemas` | Build and validate the specification from the project’s declarations. |
| `world/resources`, `world/actions`, `world/rules` | Define resources and actions. Calculate the effects of each proposed action. |
| `world/content`, `world/delivery`, `view` | Select what each participant can see and prepare its view and tools. |
| `agents/requests`, `agents/controlled_protocol` | Build model input from recorded information. |
| `agents/live`, `agents/controlled`, `agents/steps` | Run model turns and interpret tool calls. |
| `engine`, `storage`, `decisions` | Check permissions and save decisions, changes and results in SQLite. |
| `provider`, `transport`, `request_pool` | Track charges, send requests and share request limits across clients. |
| `async_runner`, `resuming` | Schedule rounds and continue interrupted runs. |
| `application` | Start and close a run, save its output and report failures. |
| `study` | Schedule replicates, record attempts and enforce the study budget. |
| `verify`, `analysis`, `viewer` | Check the logs, produce tables and transcripts, and build the offline viewer. |

## Execution path

A project calls `experiment(...)` or supplies an `ExecutionSpec` and one policy per participant. Before the run, MASE calculates [digests](glossary.md#evidence) of the project and library files. It checks the policies, completion rule and support for recovery. MASE saves the project files and writes the run inputs to `run.json`.

Each active participant decides from its permitted view of the state at the start of the round. Scripted policies receive a `View`. Model participants receive JSON and the tools selected by `view.tools`. MASE waits for network responses outside database transactions.

MASE processes the proposed actions in the configured order. It checks the participant’s rights, the resource’s current state, the expected version and the limits. A single transaction records each change and its result.

If an action repeats an identifier and its content matches, MASE returns the saved result. If the content differs, MASE refuses the action.

After the round, the optional completion rule receives a `WorldState`. The scheduler can end the run, pause it or start another round.

### Parallel studies

[`Study.run_many`](model-experiments.md#plan-replicates) checks existing attempts and prepares work in replicate order. A worker starts the next eligible run when it finishes its current run. The study log records the assignment before setup and the start before any participant can act.

The study reserves funds before each request joins the queue. When a slot opens, MASE checks whether the budget still covers the reservations. See [spending and recovery](model-experiments.md#spending-and-recovery) for the effects of a funding failure.

## State and evidence

SQLite holds the working state. MASE exports events to the world log and provider requests and charges to the accounting log. Both use JSON Lines. Each event includes the preceding event’s hash. The final hash identifies the entire log.

### World events

The world log records a document edit as a change to the previous version. For a message, the reader determines the recipients from the rights in effect when the sender sent it. A ceiling refers to groups by name.

A delivered view includes references to its content and a digest. The running world and replay both use `delivery.deliver_view` to reconstruct the view. The reader checks the JSON against the types in `world/content`.

An event can hold up to 4 MiB of content. If the initial state or a round needs more space, the event gives the number of additional parts in `parts`. The reader joins the following `effects.part` events and keeps the first event’s sequence number.

For a specification larger than 1 MiB, MASE stores interventions in the world log in parts of at most 1 MiB. The file `run.json` records their count and digest. Verification compares the specification with the log and checks the digest of `run.json`.

### Provider requests and responses

The first `dispatch.<state>` event for a request stores the full `record`. Later events store the `dispatch_id` and changed fields in `change`. Applying those changes in order reconstructs the request’s final state.

Each `blob` event identifies a body by the SHA-256 digest of its exact bytes. The log stores repeated parts once and refers to them by digest.

| Body | How MASE stores it |
|---|---|
| Canonical JSON (RFC 8785) | Each `input` item and each other top-level value of at least 256 bytes becomes a part. The body contains `null` in its place. The `parts` field lists paths and digests. The `new` field supplies parts that appear for the first time. |
| Other UTF-8 text | The `text` field preserves the original text. For a JSON object, MASE can store large top-level values as strings and record their offsets. |
| Other bytes | MASE uses Base64. |

MASE can use Base64 when another encoding would take more space. A reader restores each part and checks the digest of the reconstructed body.

### Saved output

MASE writes each log to a temporary file and verifies it before giving it the final name. One replay checks the world and accounting logs together. It also supplies the views for transcripts of scripted participants. MASE builds tables, document differences and model transcripts from the checked records.

Study runs with identical project files share one copy. See [run folders](usage.md#run-folders) for the layout and [build identity](usage.md#inspect-and-verify) for the source checks.

## Recovery and accounting

The runner locks `.state/runner.lock` and increments a counter in SQLite. The database refuses writes from a process with an outdated counter.

For a resumable run, each checkpoint records the round, the next operation, the remaining time and the completion rule’s state. It also records the digest of `run.json` and the last sequence number and hash of each log. MASE saves a copy at `.state/checkpoints/checkpoint.json`. When a policy’s state changes, a `policy.checkpoint` event records it with the decision.

A planned pause preserves the remaining time. After a crash, MASE counts the time since the last checkpoint, including time without a running process. If the clock moved backward, MASE refuses to resume.

Recovery reuses complete responses. An unanswered request keeps its reservation and blocks recovery by default. See [unknown requests](usage.md#unknown-requests) before skipping one.

An operator can add a missing response or usage report to a separate accounting log. The original evidence and decisions stay unchanged. MASE checks the new information against known values. The operator must compare the charges with the invoice.

## Verification and outcomes

During replay, MASE applies the world rules again and compares the effects and digests with the log. Separate code checks permissions, versions, delivery and event order independently of those rules. Both paths use the same JSON reader and writer, so a shared error can escape detection.

The accounting checks cover request order, reservations and charges. MASE compares the participant’s actions with the model’s tool calls and reconstructs the requests from the evidence. An interrupted turn can lack tool results. In that case MASE rebuilds the first request and checks the structure of later requests. The field `requests_rebuilt` counts requests that MASE reconstructed.

For a compatible file format, `check_evidence` checks the files, sources, hash chains and accounting without replaying the world. See [verification levels](analysis.md#load-runs-of-other-builds) and [what the evidence supports](analysis.md#what-the-evidence-supports).
