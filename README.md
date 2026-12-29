# a2a-skill-outcome

A Python reference implementation of **skill outcomes**, proposed in
[a2aproject/A2A#2670](https://github.com/a2aproject/A2A/issues/2670): an agent
reports which of its advertised skills a task delivered, with what result and
how much usage.

It implements the issue's *extension* alternative, so it runs on the released
`a2a-sdk` (tested on 1.0.3 to 1.4.1) with no protocol changes. The rules follow
§3.2.10 of the draft spec change linked from the issue.
It is experimental and not an official A2A extension.

| | |
| --- | --- |
| [`v1/spec.md`](v1/spec.md) | The extension's specification |
| [`v1/schema.json`](v1/schema.json), [`v1/vectors/`](v1/vectors/) | JSON Schema and shared test cases for any implementation |
| [`FINDINGS.md`](FINDINGS.md) | Test results and open questions about the draft |
| [`interop/`](interop/) | Official samples, JavaScript and Go clients, conformance kit, metering gateway |

## Try it

```sh
uv sync
uv run python examples/travel_agent.py
uv run pytest
```

The demo task ends in `FAILED`, yet the record shows the flight search was delivered:

```text
What a gateway can meter from the last update:
  flight-search: COMPLETED {'search': 1.0}
  book-hotel: FAILED {}
  currency-convert: unknown (no claim)
```

## Use it

**Agent:** declare the extension on the card, then use `SkillOutcomeUpdater` in
place of `TaskUpdater`.

```python
declare(card, {"flight-search": ["search"]})

# In AgentExecutor.execute():
updater = SkillOutcomeUpdater(event_queue, context, card)
await event_queue.enqueue_event(updater.new_task(context.message))
await updater.add_artifact([Part(text="...")], "flights")
updater.record("flight-search", OutcomeStatus.COMPLETED, ["flights"], {"search": 1})
await updater.complete()
```

- `record()` adds one application of a skill to any earlier ones.
- `retry()` records another try at failed work: the new status replaces the failed
  one, and usage is added. It also works in a later message of the same task. Don't use
  it for work that already completed: it raises `SkillOutcomeError` if nothing is
  unfinished, and otherwise hides another failure. If a skill has both failed and partial
  work, pass `was=` to say which kind is retried.
- `replace()` overwrites the entry with new totals, for progress within a single application.
- Create a new updater for each message, as above. It reads what the task holds by then.
  An updater kept from an earlier message would continue from old counts.
- All are sent with the next status update. Call `start_work()` to publish at once.
- In `cancel()`, reuse the running updater if there is one, as the example does.
  A new updater restores only what was published.

**Client:** ask for the extension in `A2A-Extensions` (see `opt_in()` in the
example), then read the last update.

```python
outcomes = read_record(event)  # also accepts a Task; None means no record
for reading in meter(card_at_task_start, outcomes):
    ...
```

`reading.claim` is `None` when the agent said nothing about a skill. That is
unknown, not `NOT_ATTEMPTED`. Every claim is the agent's own report, not evidence.

If an agent crashes, the SDK ends the task without a new record. `is_stale(task)` is
then true: the record holds what was reported before the crash, not the final outcome.
Work recorded since the last status update is lost, so agents should catch their own
errors and end with `failed()`, which sends the full record.

## Wire format

On the Agent Card, in `capabilities.extensions`:

```json
{
  "uri": "https://example.com/a2a/extensions/skill-outcome/v1",
  "params": { "usageUnits": { "flight-search": ["search"] } }
}
```

In `TaskStatusUpdateEvent.metadata`, which the SDK also merges into `Task.metadata`:

```json
{
  "https://example.com/a2a/extensions/skill-outcome/v1": {
    "skillOutcomes": [
      {
        "skillId": "flight-search",
        "status": "SKILL_OUTCOME_STATUS_COMPLETED",
        "artifactIds": ["flights"],
        "usageQuantities": [{ "unit": "search", "quantity": 1 }]
      }
    ],
    "recordedAt": "2026-12-22T04:30:00Z",
    "taskState": "TASK_STATE_COMPLETED"
  }
}
```

## Choices the draft does not settle

The author's extension draft is not public, so these are this implementation's own. [`v1/spec.md`](v1/spec.md) states them as rules.

- **The URI is a placeholder** (`EXTENSION_URI`). The official prefix is reserved by A2A governance.
- **The record is wrapped** in an object with a `skillOutcomes` key, so fields can be added later.
- **Opt-in:** outcomes are sent only if the client requests the extension. Once a
  task has a record, later turns keep it current without a new request. If the
  client first opts in partway through a task, earlier turns are missing.
- **Combining results:** the draft says only that repeated applications are
  `COMPLETED` if all of them completed. Here, any other mix in which something was
  delivered is `PARTIAL`, and an earlier `NOT_ATTEMPTED` is superseded once the skill runs.
- **Retries:** a retry of the same work isn't a new application. Its status replaces the
  failed one, and usage counts every try. While a task is open, the record also counts
  each skill's applications by status (`work`), because a retry in a later message can't
  be worked out from the combined status alone.
- **`taskState`** repeats the state of the status the record was sent with, so a
  record left over from before a crash can be recognised.

## Not implemented

- The optional `A2A-Skill-Outcome` response header, which is still under discussion.
- Agent Card snapshots or digests. `meter()` takes whichever card you pass it.
- Signing or verifying claims, which the draft leaves out of scope.

## Licence

Apache 2.0, the licence A2A requires for official extensions. See [LICENSE](LICENSE).
