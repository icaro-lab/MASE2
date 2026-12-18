# Experiments to run offline

Each example runs offline from the repository root with Python 3.13 or 3.14 and [uv](https://docs.astral.sh/uv/). The default commands need no provider credentials. Use a new output folder for each run.

Start with the [meeting](meeting/README.md) to trace a message from one participant to another. Then [change the goal of the counter](neutral_world/README.md) to see how the score changes.

| Question | Example | Evidence to inspect |
|---|---|---|
| When did a reply become possible? | [Meeting announcement](meeting/README.md) | Match the message to its delivery and the next write. |
| Did the participants reach a goal? | [Shared counter](neutral_world/README.md) | Compare the final record with the score. |
| What happens when a channel closes? | [Channel invitations](channels/README.md) | Compare a hidden channel with a closed one. |
| When did a correction arrive? | [Message routes](source_routes/README.md) | Match forwarded copies to delivery rounds. |
| What did a participant keep after a reset? | [Memory and shared documents](memory_cycle/README.md) | Compare the intervention with the document versions. |
| Who could read a temporary copy? | [Worker activation](worker_activation/README.md) | Inspect the worker’s view during its active round. |
| Did the ledger preserve the total? | [Transfers](resource_conservation/README.md) | Compare credits and transfers with the final balance. |
| How did participants share a document? | [Model participants](llm_group/README.md) | Read the tool calls and the resulting changes. |
| When could a participant vote? | [Voting in phases](phased_votes/README.md) | Match each vote to the phase and the tally. |
| Can a different process finish the run? | [Pause and resume](provider_wiring/README.md) | Check the checkpoint and verify the completed run. |

For a step-by-step project with a scorer and two experimental conditions, follow the [tutorial](../docs/authoring.md).
