# Findings

What testing this reference implementation of
[A2A issue #2670](https://github.com/a2aproject/A2A/issues/2670) turned up, as of
29 December 2026. Each finding says how it was found, the answer chosen, and how
that answer was tested.

**Short version:** the proposal works as an extension on today's SDKs, across three
languages and four delivery methods, and passes the official conformance kit exactly as
the plain SDK agent does. Eight questions about the draft need an answer before two
implementations would agree with each other. [`v1/spec.md`](v1/spec.md) proposes answers.

> **Correction (29 December 2026):** until this version, `retry()` could report the wrong
> status when a skill had more than one application. Usage was not affected. See "Bugs
> found and fixed".

> **Correction (22 December 2026):** until this version, the demo gateway checked a
> blocking call against the Agent Card from the end of the call, not from when the task
> was created. It also counted unfinished tasks, and missed a task whose client left
> before the end. These and other cases are listed under "Bugs found and fixed".

> **Correction (21 December 2026):** an earlier version of this file said
> `test_declare_rejects_bad_units` covered rejecting string and non-string units. Those
> cases had not been added. They are now, and removing the fix makes them fail.

## What was tested

| Area | Result |
| --- | --- |
| Test suite, `a2a-sdk` 1.4.1, Python 3.13 | 231 passed, and the same on 1.0.3, 1.2.0 and 1.3.1. An earlier 75-test version passed 8 repeat runs with no flakiness |
| Bindings: JSON-RPC, HTTP+JSON, gRPC, push notifications | Record arrives on each |
| Pause for input, cancel, cancel mid-run, second subscriber | Record is kept |
| Server restart with a SQLite task store | Record is kept |
| 200 tasks at once over real HTTP | No record mixed with another |
| Property-based tests, 5 properties with 100 random inputs each | No unexpected error |
| SDK 1.0.3, 1.1.0, 1.1.5, 1.2.0, 1.2.3, 1.3.0, 1.3.1, 1.4.0, 1.4.1 | The 75-test version passed on each |
| SDK 1.0.0 | 3 failures, so 1.0.3 is the minimum. The cause was not investigated |
| Official JavaScript SDK 1.3.0 and Go SDK 2.9.0 as clients | Both read the record |
| Official sample `helloworld`, unmodified | Opted-in client works and sees no record |
| Official sample `number_guessing_game`, unmodified, protocol v0.3 | Same |
| Official sample `helloworld`, adapted | Reports its skill |
| Official dice sample, real tools and ADK loop, scripted model | Reports both tools, including one that fails |
| Mutation testing, 30 deliberate bugs | 29 caught. The one missed is harmless |
| Shared test cases in `v1/vectors`, checked against the code and `v1/schema.json` | 4 deliberately wrong expectations all fail |
| Official conformance kit (`a2a-tck` at `5e6f37c`), its own Python agent | Same 7 failures, 205 passes and 51 skips with the extension off, declared, or sending a record on every response |
| Metering gateway (`interop/gateway.py`) in front of the demo agent | Totals per skill are correct, and re-reading a task doesn't count it twice |

**Counting accuracy** (22 December 2026): 2,000 tasks over real HTTP, with a random mix of
retries, failures, re-reads, immediate replies and clients that left early. The gateway
counted all 3,228 searches and all 1,637 completed outcomes. The version before this one
counted 983 searches. With crashes added to the mix it counted 87% of the searches, for
the reasons under "Not done".

An earlier version with 52 tests also passed on Python 3.10. The current suite has only run on 3.13.

Cost per status update: 0.04 ms and about 560 bytes for 3 skills, 9 ms and 159 KB
for 1,000. Because the record is cumulative, a long stream with many skills resends it every time.

## Questions for the proposal

These affect any implementation, in core or as an extension.

### 1. A successful retry looks partial

The draft says a skill is `COMPLETED` only if *every* application completed. A skill
that fails once and succeeds on retry is therefore `PARTIAL`, though the client got everything.

- **Answer here:** follow the draft in `record()`. `retry()` replaces only the failed status and adds the usage of every try. Work and success can then be priced separately.
- **Not enough on its own:** two failed searches and one failed search give the same entry, `FAILED`, but one successful retry makes the first `PARTIAL` and the second `COMPLETED`. An agent that resumes a task from its last record can't tell them apart. The record here therefore counts applications by status while the task is open.
- **Tested:** `tests/test_retry.py`, with shared cases in `v1/vectors/retry.json`.
- **Suggestion:** say that a retry of the same work is not a new application, and that usage still counts every try.

### 2. Most mixed results are undefined

The draft defines when a repeated skill is `COMPLETED`, but not what `FAILED` plus
`NOT_ATTEMPTED` is, or what happens when a skill marked `NOT_ATTEMPTED` runs later.

- **Answer here:** equal results stay as they are. An earlier `NOT_ATTEMPTED` is superseded when the skill runs. `FAILED` and `NOT_ATTEMPTED` give `FAILED`. Every other mix is `PARTIAL`.
- **Tested:** ten combinations, plus random sequences in `test_merging_follows_the_draft`.
- **Suggestion:** add this table to the draft.

### 3. "Only skills on the card" conflicts with "complete record"

If a skill is removed from the card while a task is paused, keeping its outcome breaks
the first rule and dropping it breaks the second.

- **Answer here:** keep it, log a warning, and refuse new work under the removed skill. `meter()` marks it unverifiable for the consumer. Dropping it would hide work that was delivered.
- **Tested:** `test_outcome_of_a_since_removed_skill_is_kept`, `test_meter_keeps_unknown_apart_from_not_attempted`.
- **Suggestion:** require the skill to be on the card *when the outcome was recorded*.
- **Update (21 December 2026):** the draft now checks outcomes against the Agent Card in effect when the task was created, which resolves this. This implementation follows it.

### 4. Core cannot say "no skills were applied"

A protobuf `repeated` field looks the same when empty and when never set. A consumer
cannot tell "I applied nothing" from "I forgot to report".

- **Answer here:** the extension sends an object with an empty list, which is different from no record. `read_record()` returns `[]` or `None`.
- **Tested:** `test_meter_without_a_record_knows_nothing`, and a cancel before any work in `test_cancel_while_running_reports_everything_done`.
- **Suggestion:** wrap the list in a message, such as `SkillOutcomeReport { repeated SkillOutcome outcomes = 1; }`.

### 5. A missing skill needs a defined meaning

This was raised on the issue. A skill missing from the record could be read as "not attempted".

- **Answer here:** `meter()` returns every skill on the card, with no claim for missing ones.
- **Tested:** `test_meter_keeps_unknown_apart_from_not_attempted`.
- **Suggestion:** state that missing means unknown.

### 6. A crash loses the final record

If the agent's code raises, the Python SDK writes `FAILED` itself and the agent cannot
add a record. That breaks "must be set on every terminal status".

- **Answer here:** the stored task keeps the last record the agent published, so publish after each skill. `taskState` repeats the state of the status the record was sent with, so `is_stale()` can tell that the task ended without the agent. Agents should still catch their own errors, as the dice example does.
- **Why not the time:** an earlier version compared timestamps. A crash in the same instant as the last record, or a clock change, could make an old record look final, as [VoiceScapee pointed out](https://github.com/a2aproject/A2A/issues/2670#issuecomment-7998988381). A task that has ended can't change state again, so its state can't match by accident.
- **Tested:** `test_crash_leaves_the_last_record_marked_stale`, `test_a_crash_at_the_same_moment_is_still_noticed`, and a tool that raises in `interop/official_samples.py`.
- **Suggestion:** apply the rule only to statuses the agent writes, so a final status without a record means unknown. If an SDK copies the last record, the copy must show the state it was recorded in, or it looks final. A2A 1.1's `generation` could also order this, but a clock is not reliable enough.

### 7. Extension activation and metering pull against each other

Extensions must be off unless the client asks for them, but a gateway needs the record
whether or not the client asked.

- **Answer here:** the gateway adds the extension to requests it forwards. Clients may then see metadata they didn't request, which they ignore.
- **Tested:** `test_gateway_meters_clients_that_did_not_opt_in`.
- **Suggestion:** this is an argument for core, where the record is always on when the card declares it.

### 8. Cumulative records grow

Every status repeats the whole record. This is simple and robust, and costs little at realistic sizes (see above).

- **Suggestion:** keep the rule, and note that agents need not put the record on every non-terminal status.

## Bugs found and fixed in this package

| Problem | Fix | Test |
| --- | --- | --- |
| `NaN` anywhere in a peer's metadata crashed the reader. Protobuf's JSON parser accepts `NaN`, so a peer can send it | Convert only our own key, and report bad values as `SkillOutcomeError` | `test_non_json_numbers_*` |
| A malformed stored record made a task impossible to resume or cancel | Log it and report nothing, rather than a record that looks complete | `test_malformed_stored_record_does_not_block_the_task` |
| Cancelling early, or before outcomes were published, lost them | `new_task()` starts with an empty record, and the example cancels through the running updater | `test_cancel_while_running_reports_everything_done` |
| `declare(card, {"a": "search"})` declared six one-letter units | Reject strings and non-string units | `test_declare_rejects_bad_units` |
| `update_status` dropped parameters a later SDK might add | Pass them on | `test_parameters_added_by_a_later_sdk_are_passed_on` |
| A retry through `replace()` lost the usage of the failed try, and of earlier work under the same skill | Add `retry()` | `tests/test_retry.py` |
| A retry changed the status of the wrong work. In a later message, one success hid every earlier failure (`COMPLETED`, not `PARTIAL`). In the same message, retrying several failures left `PARTIAL`, not `COMPLETED`. Usage was right. The first case was [reported by Staceymoe](https://github.com/a2aproject/A2A/issues/2670#issuecomment-8134073072) and [extended by DeepNeuron](https://github.com/a2aproject/A2A/issues/2670#issuecomment-8134291014) | Count each skill's applications by status, and keep the counts with the task while it is open | `tests/test_retry.py` |
| After a crash, the old record looked final | Add `is_stale()`, which first compared times and now compares states | `test_crash_leaves_the_last_record_marked_stale`, `test_a_crash_at_the_same_moment_is_still_noticed` |
| Gateway: a blocking call was checked against the card from its end | Read the card before forwarding the request | `test_a_card_change_mid_task_is_metered_against_the_start_card` |
| Gateway: unfinished tasks were counted | Count a task once it ends | `test_paused_task_is_counted_once_it_ends` |
| Gateway: a task was missed if its client left early, never came back, or the agent crashed | Ask the agent for tasks whose end was not seen | `test_a_client_that_never_comes_back_is_still_metered`, `test_a_crash_is_counted_and_marked_stale` |
| Gateway: a late, older event replaced the final record | Ignore it | `test_a_late_older_event_does_not_replace_the_final_record` |
| Gateway: a record without `taskState`, from an older version, was counted as if it were final | List the task under `staleUnknown` | `test_an_ended_task_whose_record_has_no_state_is_listed_as_unknown` |
| Gateway: tasks without a record were invisible, and List Tasks was not read | List them as unreported, and read lists | `test_a_task_without_a_record_is_listed_as_unreported`, `test_records_in_a_task_list_are_read` |
| Gateway: an absurd quantity crashed the ledger | Flag it instead of counting it | `test_an_absurd_quantity_is_flagged_not_counted` |
| The SDK requirement was stricter than needed | Lowered from 1.4.1 to 1.0.3 | The version runs above |

The cancel fix relies on the updater being in the same process. On another replica,
cancel still sees only published outcomes.

## Bug found in the official samples

In [a2a-samples](https://github.com/a2aproject/a2a-samples) at `81e5f1b`,
`check_prime` in `dice_agent_rest/agent.py` and `dice_agent_grpc/agent.py` says 9, 15, 21
and 25 are prime. The `break` is outside the `if`, so only division by 2 is tried.

```diff
             if number % i == 0:
                 is_prime = False
-            break
+                break
```

Tested on every integer from -5 to 1999: 697 wrong answers before, none after. A search of
the repository's issues found no existing report. It is now reported as
[a2a-samples#808](https://github.com/a2aproject/a2a-samples/issues/808).

It also shows why an outcome is only a claim: this agent would report `COMPLETED` with a wrong answer.

## Not done

- **One missed mutation:** removing the `if artifact_id` check changes nothing that matters.
- **The kit's 7 failures** are in its own agent on SDK 1.4.1: missing Agent Card cache headers and some error codes. They were not investigated further.
- **Samples that need an API key** were not run with a real model.
- **The `A2A-Skill-Outcome` header and card snapshots** are not implemented. Both are still under discussion.
- **Crashes can still lose work.** Outcomes recorded since the last status update are gone, and when a blocking call crashes the error reply has no task ID, so the gateway never learns of the task. An agent that catches its own errors avoids both.
- **The demo gateway** covers one agent, keeps its ledger in memory, and reads only the public Agent Card, so a skill found only on the extended card is flagged rather than counted.
- **The extension URI** is a placeholder until the proposal publishes one.

## Run it again

```sh
uv sync && uv run pytest
git clone https://github.com/a2aproject/a2a-samples /tmp/a2a-samples
uv run --with google-adk python interop/official_samples.py /tmp/a2a-samples
uv run python interop/serve.py 9700   # then run interop/js or interop/go against it
git clone https://github.com/a2aproject/a2a-tck /tmp/a2a-tck
uv run python interop/tck_agent.py /tmp/a2a-tck always   # then run_tck.py in the kit
```
