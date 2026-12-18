# Security and trust

Project code runs in the same process as MASE. It can read files, start programs and use the network with the local user account’s permissions. The [glossary](glossary.md#evidence) calls this host authority.

Run only trusted projects. Review the policies, custom actions, completion rules and scorers first. Report suspected vulnerabilities through the [security policy](../SECURITY.md).

## Participant authority

Inside the experiment, a model can reply with text or call a tool. MASE checks who made each call and whether that participant has the required right. A message that says “You can edit the plan” leaves the recipient’s permissions unchanged.

These rights apply to resources in the experiment. Python callbacks can still access local files and external services. Keep databases and private services out of the tools available to participants.

## Protected research data

A run folder can contain exact model inputs and responses, private documents, policy state and failure diagnostics. Treat backups, exported runs and viewer pages as copies of the research data. The command `mase inspect --content` can also display participant text.

Treat participant text as untrusted input. When a model analyzes a transcript, keep the transcript separate from the instructions for that model. A code block preserves the text, including any instructions it contains.

Store runs and studies outside the Git working tree. Check `git status` before committing project files.

### Provider keys

- Read a key when creating the network transport. Importing MASE reads no key and sends no request.
- Keep keys out of source files, command arguments, model instructions, fixtures and `project_manifest`.
- Use separate keys for OpenAI and OpenRouter. Set `allow_network=True` only for runs that can send requests to a provider.

Before storing or sending a model request, MASE checks whether it contains the transport’s key. If it finds the key, MASE withholds the request and stops the run with `credential_exposure`. Other secrets can still appear in the saved data.

## Provider and resource limits

Set [budgets](model-experiments.md#set-budgets-and-estimate-cost) before starting a study. A request with an unknown outcome keeps its reservation. An operator can add a response or usage report later with [`mase reconcile-response`](usage.md#provider-accounting). Compare the reported charges with the provider’s invoice.

For OpenRouter, MASE records the outgoing request and checks the routing details that OpenRouter reports. Only OpenRouter can confirm exactly what it forwarded.

MASE checks [time limits](usage.md#time-limits) between calls to project code. A Python callback can delay a check until it returns. After `mase stop`, MASE applies no further actions. A callback already running can continue.

## Evidence limits

Verification checks the saved project files, world events and provider records. A source digest identifies the saved files. It cannot prove which code Python loaded or what a callback did outside MASE. The file `run.json` lists the main dependencies.

The project defines its scientific measures. Check custom actions and scorers against cases with known outcomes. See [What the evidence supports](analysis.md#what-the-evidence-supports) for the limits of replay, delivery records and scores.
