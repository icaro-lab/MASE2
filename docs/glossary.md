# Glossary

Select a term to open the corresponding guide. Names in code font appear in Python or in the saved files.

## The experiment

| Term | Meaning |
|---|---|
| [Experiment](concepts.md#1-the-world-runs-in-rounds) | The task, conditions and measures that a project defines. The function `experiment(...)` builds a request for one run. |
| [Condition](concepts.md#1-the-world-runs-in-rounds) | One version of the task or settings in a comparison, such as a neutral message or an urgent one. |
| [Replicate](model-experiments.md#plan-replicates) | One repetition of a condition. A study can assign several replicates to the same condition. |
| [Run](concepts.md#1-the-world-runs-in-rounds) | One attempt to carry out a condition, with its own output folder. |
| [Execution](concepts.md#1-the-world-runs-in-rounds) | A run in progress or after it ends. The Python names `ExecutionSpec` and `ExecutionId` use this term. |
| [Study](analysis.md#studies-and-attempts) | A collection of runs grouped by condition and replicate. MASE stores the plan and results in a study folder. |
| [Cell](analysis.md#studies-and-attempts) | One condition and one replicate of a study. |
| [Attempt](analysis.md#studies-and-attempts) | One run for a given condition and replicate. Study attempts start at 1. Within a model step, request attempts start at 0. |
| [Accepted attempt](analysis.md#studies-and-attempts) | The first attempt for a condition and replicate that meets the study’s acceptance rules. |

## Time

| Term | Meaning |
|---|---|
| [Round](concepts.md#1-the-world-runs-in-rounds) | All active participants decide from their views of the same starting state. MASE then processes their actions in order. |
| [Turn](concepts.md#8-model-participants) | The work of one participant in one round. |
| [Step](concepts.md#8-model-participants) | One exchange with a model during a turn. A retry repeats the request within that step. |
| [Cycle](patterns.md) | A group of rounds that a study repeats. MASE has no setting for it. |
| [Horizon](concepts.md#1-the-world-runs-in-rounds) | The final round allowed by the specification. The stop reason `horizon_exhausted` means the run used all available rounds. |
| [Checkpoint](usage.md#pause-and-resume) | The state MASE saves to continue a run after an interruption. |
| [Wall limit](usage.md#time-limits) | The time available for the rounds of a run, in seconds (`wall_limit_seconds`). |

## The world

| Term | Meaning |
|---|---|
| [World](concepts.md#1-the-world-runs-in-rounds) | The participants, shared resources, permissions and current state of an experiment. |
| [Participant](concepts.md#2-participants) | An agent in the experiment. Each participant has a name and a policy. |
| [Policy](concepts.md#2-participants) | The rule or model that chooses a participant’s actions from its view. |
| [Scripted participant](concepts.md#2-participants) | A participant whose actions come from Python code. |
| [Model participant](concepts.md#8-model-participants) | A participant whose actions come from the tool calls of a language model. |
| [Controlled participant](concepts.md#2-participants) | Python chooses the actions. A language model writes messages for which Python supplies a brief. |
| [Peer](patterns.md#peers) | A participant that interacts with the agent under study. |
| [Resource](concepts.md#3-resources) | A record, a document, a channel, or a factory. |
| [Record](concepts.md#3-resources) | One JSON value with a version number. |
| [Document](concepts.md#3-resources) | Text with a media type and a version number. Each edit creates a new version. |
| [Channel](concepts.md#6-channels-and-membership) | A sequence of messages with a set of members. |
| [Factory](concepts.md#3-resources) | A resource that lets participants create documents or channels, or start workers. |
| [Scope (`ScopeSpec`)](concepts.md#3-resources) | A shared limit on what participants create through factories. |
| [Worker](concepts.md#10-interventions-and-workers) | A declared participant that starts inactive and that another participant can start. |
| [Right](concepts.md#4-rights-ceilings-and-visibility) | Permission to use a resource. Examples include `read`, `write`, `share`, `create` and rights for custom actions. |
| [Ceiling](concepts.md#4-rights-ceilings-and-visibility) | The full set of rights that a participant can acquire on a resource. |
| [Action](concepts.md#5-actions-results-and-versions) | One change that a participant proposes. MASE applies it only if the rules allow it. |
| [Decision](concepts.md#1-the-world-runs-in-rounds) | The actions a participant proposes during one turn. |
| [Custom action](concepts.md#11-custom-actions) | A change to one record that the project defines in Python. Its name is also the required right. |
| [Intervention](concepts.md#10-interventions-and-workers) | A change to permissions, participation or memory scheduled for the start of a particular round. |
| [Queued call](concepts.md#5-actions-results-and-versions) | A tool call that MASE has accepted for later processing. MASE checks the action against the world state when its turn comes. |
| [Applied action](concepts.md#5-actions-results-and-versions) | An action with outcome `committed`. The action can leave the value unchanged. |
| [Required write (`due_rounds`)](concepts.md#12-ending-scoring-and-evidence) | A write that the designated participant must complete in a specified round. MASE records a missed write in `due.csv`. |
| [Completion rule](concepts.md#12-ending-scoring-and-evidence) | Project code that MASE calls after each round. It can end the run before the last round. |

## What a model receives

| Term | Meaning |
|---|---|
| [View](concepts.md#7-what-a-participant-sees) | What a participant sees at the start of its turn. |
| [Update](concepts.md#7-what-a-participant-sees) | The participant’s view for the current round, encoded as JSON for a model. |
| [Primer](concepts.md#8-model-participants) | The optional first part of the system prompt. It explains the rules and the tools available in the experiment. |
| [Instructions](model-experiments.md#write-the-instructions) | The part of the system prompt that specifies the participant’s role and goal. |
| [Tool](concepts.md#8-model-participants) | An action or a read that the model can call. |
| [Strict decoding (`view.strict`)](concepts.md#8-model-participants) | A request for the provider to enforce a compatible tool schema when generating a call. |
| [Call check (`view.check_calls`)](concepts.md#8-model-participants) | A check during the turn that lets the model see a refusal before it proposes another action. |
| [Allowance](concepts.md#8-model-participants) | The number of reads or actions that a participant can still use during its turn. |
| [History](concepts.md#9-memory) | Earlier turns included in the model’s input. The setting `memory_rounds` limits how many rounds remain visible. |
| [Kept message (`keep_rounds`)](concepts.md#9-memory) | A received message that stays in the update for a set number of rounds. |
| [Notice](concepts.md#7-what-a-participant-sees) | A line in the view about a change of access or membership, or about a turn that MASE could not process. |

## Providers and cost

| Term | Meaning |
|---|---|
| [Target](model-experiments.md#choose-a-model) | The model, provider and limits for one request. |
| [Endpoint, tag](model-experiments.md#select-an-openrouter-endpoint) | An endpoint serves a particular model through OpenRouter. Its tag identifies the route in the endpoint catalog. |
| [Profile](model-experiments.md#select-an-openrouter-endpoint) | The endpoint settings, capabilities and prices returned by `resolve_openrouter`. |
| [Upstream attempt](model-experiments.md#select-an-openrouter-endpoint) | A request that OpenRouter forwards to a provider. MASE requires OpenRouter to report a single attempt. |
| [Transport](model-experiments.md#choose-a-model) | A Python object that sends requests to a provider or to an offline script. |
| [Fixture](authoring.md#the-offline-model) | A Python function that replies to model requests locally. It needs no provider key and incurs no charges. |
| [Budget](model-experiments.md#set-budgets-and-estimate-cost) | Limits on calls, tokens and cost for a participant. A study can also limit total spending across runs. |
| [Nanodollar](usage.md#provider-accounting) | One billionth of a US dollar. USD 1 is 1,000,000,000 nanodollars. MASE counts money in whole nanodollars. |
| [Request pool](usage.md#several-routes-on-one-account) | A shared limit on simultaneous requests across clients in one event loop. It can also limit how often requests start. |
| [Retry](usage.md#retries) | Another attempt at the same model step. The previous attempt can have stopped before MASE sent any bytes. |
| [Model request](usage.md#provider-accounting) | A request for a model to produce a response. Each retry has a separate entry in the accounting log. |
| [Dispatch](usage.md#provider-accounting) | One attempt to obtain a model response. The accounting log records the attempt even if MASE cancels it before sending. |
| [Count request](usage.md#provider-accounting) | A request for OpenAI to count input tokens before generation. MASE calculates a local upper bound for OpenRouter. |
| [Reservation](usage.md#provider-accounting) | The amount MASE sets aside for a request. The provider can report a larger charge. |
| [Unresolved cost](usage.md#provider-accounting) | The total amount reserved for requests whose charges remain unknown. |
| [Unknown request](usage.md#unknown-requests) | A request for which MASE cannot determine the outcome. The provider might have processed it. |

## Evidence

| Term | Meaning |
|---|---|
| [Operator](usage.md#pause-and-resume) | The person who starts, pauses, stops, and resumes runs on the computer. |
| [Host authority](security.md) | The permissions that project code inherits from the local user account. |
| [Run inputs (`run.json`)](usage.md#run-folders) | The specification, settings, source digests and MASE build that identify a run. |
| [Checksum](usage.md#inspect-and-verify) | A value calculated from a file to detect a change in its contents. |
| [Digest](authoring.md#peer-policies) | A value that a hash function calculates from bytes. Different digests indicate different inputs. |
| [Design digest](analysis.md#studies-and-attempts) | A digest of the settings and sources that must match when a project repeats an attempt. |
| [Runtime digest](analysis.md#studies-and-attempts) | A digest of the MASE build, Python minor version, dependency versions and settings shared by all runs of a study. |
| [Evidence](concepts.md#12-ending-scoring-and-evidence) | The world and accounting logs. They record events, model requests and available responses. |
| [Verification](concepts.md#12-ending-scoring-and-evidence) | The checks MASE performs on saved files, world events and provider accounting. |
| [Invariant](architecture.md#verification-and-outcomes) | A rule that must hold after every event. For example, a participant must hold the required right when an action takes effect. |
| [Replay](analysis.md#load-runs-of-other-builds) | MASE applies the world rules to the logged events again and compares the results with the log. |
| [Validity](model-experiments.md#decide-what-makes-a-run-valid) | The scorer’s judgment that a run meets the study’s inclusion criteria. |
| [Useful completion](authoring.md#how-the-scorer-works) | The scorer’s judgment that a participant achieved the task under the study rules. |
| [Scorer](concepts.md#12-ending-scoring-and-evidence) | A project function that calculates measures from the verified evidence and cites the events it used. |
| [Build](usage.md#inspect-and-verify) | The exact MASE software used for a run. The field `platform.package_digest` in `run.json` identifies the package source. |
