# A2A Protocol Extension: Skill Outcome (v1, experimental draft)

- **URI:** `https://example.com/a2a/extensions/skill-outcome/v1` (placeholder, see Section 2)
- **Type:** Data-only extension
- **Version:** 0.1.0 (draft)
- **Status:** Experimental and not official. It is not hosted or endorsed by the A2A project.
- **Proposal:** [a2aproject/A2A#2670](https://github.com/a2aproject/A2A/issues/2670)
- **Reference implementation:** the Python package in this repository
- **Machine-readable:** [`schema.json`](schema.json) and the shared test cases in [`vectors/`](vectors/)

The key words MUST, MUST NOT, REQUIRED, SHOULD, SHOULD NOT, RECOMMENDED, MAY and OPTIONAL
are to be interpreted as described in [RFC 2119](https://www.rfc-editor.org/rfc/rfc2119)
and [RFC 8174](https://www.rfc-editor.org/rfc/rfc8174) when, and only when, they appear in
all capitals.

## 1. Abstract

A `TaskState` says whether an agent has stopped working, not what it delivered. An agent
that advertises several skills chooses which to apply after a request arrives, may apply
more than one, and may deliver only part of the work. Clients, gateways and billing
systems therefore cannot tell from a response which advertised skills were delivered,
with what result, or how much usage they consumed.

This extension defines a **skill outcome record**: the agent's own report, carried in
task metadata, of each advertised skill it applied to a task. It is the extension form
of the core change proposed in the issue above. The same rules apply in both forms, and
Section 9 maps one onto the other.

## 2. Extension URI

The URI above is a placeholder, used until the proposal adopts one. An official
extension would use the `https://a2a-protocol.org/extensions/` prefix, which only the
A2A project may assign. The URI is an identifier. HTTP access to it is not expected.

## 3. Agent Card declaration

An agent that reports skill outcomes MUST declare this extension in
`AgentCard.capabilities.extensions`:

```json
{
  "uri": "https://example.com/a2a/extensions/skill-outcome/v1",
  "required": false,
  "params": {
    "usageUnits": {
      "flight-search": ["search"],
      "book-hotel": ["booking"]
    }
  }
}
```

| Field | Type | Required | Description |
| :-- | :-- | :-- | :-- |
| `usageUnits` | object | No | Keys are `AgentSkill.id` values in the same card. Each value lists the units that skill reports usage in. |

Rules:

1. Each key of `usageUnits` MUST be the `id` of a skill in the same card.
2. Each unit MUST match `[a-z*][a-z0-9_.*-]*`, which is an RFC 9651 key, and MUST NOT be
   `status`, so it can also be carried in the response header proposed in the core change.
3. A skill not listed in `usageUnits` reports no usage.
4. Agents SHOULD set `required` to `false`. Clients that do not understand the record lose
   nothing by ignoring it.

## 4. Activation

The extension is inactive by default. A client activates it by listing the URI in the
`A2A-Extensions` service parameter.

1. An agent MUST NOT add a record to a task unless the extension was requested for that
   task.
2. Once a task carries a record, the agent MUST keep it up to date until the task ends,
   even if a later request for the same task does not repeat the activation. Otherwise
   the stored record would stop being complete without saying so.
3. Records describe the task, so a client that resumes a task started by someone else
   may see a record it did not request. Clients ignore records they do not understand.

An intermediary, such as a metering gateway, MAY add the URI to requests it forwards
in order to meter them. The client then receives records it did not ask for. This is a
deployment decision and SHOULD be documented by whoever operates the intermediary.

## 5. The record

### 5.1 Where it appears

The record is a JSON object, stored under the extension URI as key:

- in `TaskStatusUpdateEvent.metadata` of each status update that carries it, and
- in `Task.metadata` of the initial task and of any task the agent returns.

A2A servers merge status update metadata into `Task.metadata`, so the stored task holds
the most recent record.

```json
{
  "https://example.com/a2a/extensions/skill-outcome/v1": {
    "skillOutcomes": [
      {
        "skillId": "flight-search",
        "status": "SKILL_OUTCOME_STATUS_COMPLETED",
        "artifactIds": ["flights"],
        "usageQuantities": [{ "unit": "search", "quantity": 1 }]
      },
      { "skillId": "book-hotel", "status": "SKILL_OUTCOME_STATUS_FAILED" }
    ]
  }
}
```

### 5.2 Fields

| Field | Type | Required | Description |
| :-- | :-- | :-- | :-- |
| `skillOutcomes` | array of SkillOutcome | Yes | The skills applied to the task so far. An empty array means none. |
| `recordedAt` | string | No | The timestamp of the status the record was published with, in ISO 8601. For information only. |
| `taskState` | string | No | The `TaskState` of the status the record was published with, for example `TASK_STATE_WORKING`. |
| `work` | object | No | For the agent's own use, while the task is open. See "Retries" in Section 5.3. |

SkillOutcome:

| Field | Type | Required | Description |
| :-- | :-- | :-- | :-- |
| `skillId` | string | Yes | The `id` of an `AgentSkill`. Non-empty. |
| `status` | string | Yes | One of the four values below. |
| `artifactIds` | array of string | No | The task's artifacts that this skill produced or updated. |
| `usageQuantities` | array of `{unit, quantity}` | No | Usage in declared units. `quantity` is a non-negative number. |

Status values, the ProtoJSON names of the enum in the core proposal:

| Value | Meaning |
| :-- | :-- |
| `SKILL_OUTCOME_STATUS_COMPLETED` | Delivered everything it was applied to deliver. |
| `SKILL_OUTCOME_STATUS_PARTIAL` | Delivered part of its output. |
| `SKILL_OUTCOME_STATUS_FAILED` | Attempted, and delivered nothing usable. |
| `SKILL_OUTCOME_STATUS_NOT_ATTEMPTED` | Selected, but not started. |

`SKILL_OUTCOME_STATUS_UNSPECIFIED` MUST NOT be sent. Fields not defined here MUST be
ignored by receivers, so later versions can add them.

### 5.3 Agent requirements

When the extension is active for a task, the agent:

1. MUST include the record in the metadata of every status update whose state is
   terminal (`COMPLETED`, `FAILED`, `CANCELED`, `REJECTED`) or interrupted
   (`INPUT_REQUIRED`, `AUTH_REQUIRED`), and MAY include it in others.
2. MUST make the record cumulative: each record holds the complete outcome of the task
   up to that point, not a change since the last one.
3. SHOULD include the record, empty if necessary, in the initial `Task` it creates, so
   that a task cancelled before its first status update still carries one.
4. MUST NOT list the same `skillId` twice, and MUST NOT list a unit twice in one entry.
5. MUST use only skills, and units declared for them, in the Agent Card the client
   could retrieve when the task was created. Internal skills MUST NOT appear.
6. MUST NOT remove an outcome because its skill or unit was later removed from the card.
   The outcome was valid when it was recorded, and the record must stay complete.
7. MUST reference in `artifactIds` only artifacts of the same task.
8. MUST NOT report a negative, infinite or NaN quantity.
9. SHOULD set `taskState` to the state, and `recordedAt` to the timestamp, of the status
   it publishes the record with. If something else ends the task, such as the SDK after a
   crash, the states differ, which shows that the record is not the final outcome.

A skill applied more than once is reported as one entry. Its quantities are summed and
its artifacts are joined. Its status is combined in order of application:

| Earlier | Later | Combined |
| :-- | :-- | :-- |
| any | the same | unchanged |
| `NOT_ATTEMPTED` | any | the later status |
| `FAILED` | `NOT_ATTEMPTED` | `FAILED` |
| any other pair | | `PARTIAL` |

As a result, a skill is `COMPLETED` only if every application completed.

#### Retries

A retry of the same piece of work is not a new application. The agent MAY report the
retry's status in place of the failed one. It MUST still add the usage of every try,
because `usageQuantities` says how much work was done and `status` says how it ended.

The combined status alone is not enough to do this. If two applications failed and one
is retried successfully, the skill is `PARTIAL`, but if only one had failed, it is
`COMPLETED`. Both start from the same entry: `FAILED`. The agent therefore needs to know
how many applications have each status, also when the retry comes in a later message.

An agent MAY keep these counts in `work`, for example
`{"flight-search": {"completed": 1, "failed": 2}}`, with the keys `completed`,
`partial`, `failed` and `not_attempted`. It SHOULD leave `work` out of a record with a
terminal status, because no retry can follow. Clients MUST NOT meter by `work`.

[`vectors/retry.json`](vectors/retry.json) has examples.

### 5.4 Independence from task state

A skill's status is independent of the task's state. A task that ends `FAILED` may hold
`COMPLETED` skills, and a `COMPLETED` task may hold a `NOT_ATTEMPTED` skill. The record
does not change task lifecycle semantics.

## 6. Clients

1. A client MUST treat a record as the agent's claim about its own work, not as
   evidence that the work was done (Section 8).
2. A client receiving a stream needs only the most recent record.
3. A record that breaks Section 5.2 or rules 4 and 8 of Section 5.3 is malformed. The
   client MUST discard the whole record and SHOULD still process the task. One bad entry
   makes the totals of the rest unreliable.
4. A value elsewhere in the metadata, such as a number JSON cannot represent, MUST NOT
   cause the record to be rejected.
5. If a record's `taskState` differs from the state of its task, the record is stale. It
   still holds what the agent reported before that status, and a skill missing from it is
   unknown. Without a known `taskState`, it is unknown whether the record is stale. A
   client SHOULD NOT decide this from `recordedAt`, because two times can be equal by
   accident.

## 7. Metering

A consumer that meters by skill reads each skill on the card in one of three ways:

| Reading | Meaning |
| :-- | :-- |
| An entry with a status | The agent's claim, as reported. |
| An entry with `NOT_ATTEMPTED` | A claim that the skill was selected but not started. |
| No entry | No claim. This is unknown, and MUST NOT be read as `NOT_ATTEMPTED`. |

No record at all is also no claim, while an empty record claims that no skill was
applied.

A consumer SHOULD check entries against the Agent Card that was live when the task
started, not the current one. An entry whose skill or unit that card does not declare
SHOULD be kept and marked unverifiable, not rejected. Because records are cumulative,
a consumer SHOULD keep only the latest record per task, so reading a task twice never
counts it twice. It SHOULD count a task only once it has ended, and MUST NOT let a
record from before the end replace the one from the end.

Usage and status can be priced separately. For example, at 1.00 for each `search` and
0.50 for `COMPLETED`, a search whose result was lost costs 1.00. If a retry searches
again and succeeds, the task costs 2.50. If the retry only sends the saved result, it
costs 1.50. A task has one status per skill, so a fee for each result needs a unit of
its own.

## 8. Security considerations

- **Self-reporting.** A record is a claim. Verifying it, for example by checking the
  referenced artifacts, produces a separate record owned by whoever checked. This
  extension defines no signature. Binding a claim to its issuer is left to other
  extensions.
- **Disclosure.** A record reveals which advertised skill handled a request. Agents
  report only skills already on a card the client can retrieve. An agent that does not
  want to disclose this does not declare the extension.
- **Authorization.** Reporting an outcome neither grants nor implies permission to
  invoke a skill.
- **Size.** Every status may repeat the whole record. A receiver MAY reject records over
  a size it chooses.

## 9. Relation to the core proposal

| Core proposal | This extension |
| :-- | :-- |
| `AgentCapabilities.skill_outcomes = true` | The extension declared on the card |
| `AgentSkill.usage_units` | `params.usageUnits[skillId]` |
| `TaskStatus.skill_outcomes` | `metadata[URI].skillOutcomes` on the status update and the task |
| Always on when declared | Active when requested (Section 4) |
| An empty and an unset `repeated` field look the same | An empty array differs from no record |
| `A2A-Skill-Outcome` response header | Not defined |

## 10. Open questions

1. Should the record also carry a digest of the Agent Card the task started under, so
   that consumers can check entries without fetching old cards?
2. Should `PARTIAL` carry a measure of how much was delivered?
3. Should a shared vocabulary of usage units be defined?
4. Should responses that return a `Message` and no `Task` carry outcomes?
