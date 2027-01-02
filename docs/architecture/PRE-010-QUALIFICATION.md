# Reviewing a qualification plan

Use this procedure to compare a proposed test list with independent evidence. Keep the full reference run, its settings and every original result. The tools give advice only. A zero exit does not authorize skipping tests, merging or releasing.

Read the [architecture requirements](PRE-010.md) and [measurement targets](PRE-010-TARGETS.md) first. Use a trusted checkout containing the reviewed tools. Run each command from its root in a fresh process on an authorized test host. Set BASE and HEAD_ROOT to distinct, complete, immutable source exports, including hidden files. Give OUT a fresh directory outside both exports. Preserve the command, input identities, exit status, standard output and errors for each step.

## Establish the comparison

~~~sh
python -B -m tools.qualification.plan
python -B tools/qualification/impact.py "$BASE" > "$OUT/base.json"
python -B tools/qualification/impact.py "$HEAD_ROOT" > "$OUT/head.json"
~~~

The first command defaults to full coverage. Stop on an inventory error. Compare both inventories to the actual revision diff. Check ownership, deletions, both ends of renames, storage operations, dynamic dependencies and downstream consumers. Reviewers should derive expected obligations independently of the proposed list.

Prepare two separate UTF-8 JSON files. Use the exact suite-relative test IDs, including parameters. Keep platform and invocation identities distinct.

- **proposal.json** is an array of proposed IDs. Include every required test and the entire affected submodule, consumer suite or safeguard.
- **review.json** contains the fields below. Authenticate the review and the original evidence separately. Never copy the proposal into the reference.

| Field | Contents |
|---|---|
| impact | Object with reviewed inventory digests in base and candidate, path arrays changed and internal, and event change, group, nightly or release. Leave internal empty without independent qualification. |
| additions, expected | Arrays of additional owners and independently expected impact labels. Additions can only widen coverage. |
| matrices | Object with base and candidate digests. For each export use `impact.digest(combinations.plan(root))` with a Path root and the reviewed modules from `tools.qualification`. Review valid combinations, refusals, upgrades and disable behavior. |
| full, scopes | Ordered full roster and an array of Scope records. Map every expected label except full to a scope with all affected IDs in broad. Include unchanged scopes and their providers. |
| bounded, prior_misses | Boolean indicating a verified complete mapping and an array of scope names with unresolved misses. |
| reviews | Array of independent Review records. Use the exact [qualification record fields](../../tools/qualification/qualification.py), including original reviewed scopes. Encode tuples as arrays. Start with an empty array when proof is unavailable. |

## Verify proof and read the decision

Use `evidence.collect_review` with the original scope, every attempt in order and the independently retained invocation inventory. Check source, dependencies, environment and test definitions. Require success, failure, disabled-state, compatibility, isolation and recovery witnesses. Keep each worker's ordered collection, setup, call and teardown reports, controller mirrors for distributed runs and original outcome lines. Preserve failed attempts even after a successful retry. Missing, expired or unsuccessful proof suspends the scope and its dependent consumers.

~~~sh
python -B -m tools.qualification.plan --shadow "$BASE" "$HEAD_ROOT" "$OUT/review.json" "$OUT/proposal.json" > "$OUT/plan.json"
~~~

Read mandatory first. It always requires full coverage. Inspect consistent, reasons, missing and suspended before interpreting shadow. A missing dependency, unknown owner, conflicting mapping or omitted obligation blocks consistency. Preserve the failure even if the suite passes. Suspended proof, changed feature matrices and full events keep the shadow at full coverage. Treat a missing or unreadable report as unresolved.

## Reproduce a miss and review recovery

Freeze the proposed historical selections independently before opening the expected records. Preserve the before and after identities, original observation, platform, suite, old detectors, restored conditions, later regressions, edges and broader obligations for each record.

~~~sh
python -B tools/qualification/replay.py > "$OUT/expected.json"
python -B tools/qualification/replay.py "$OUT/selected.json" > "$OUT/comparison.json"
~~~

On a miss, keep the original selection and comparison. Repair the mapping and add a distinct regression. Verify that its exact suite and node ID collect alone and fail before repair, then pass after repair. Keep two distinct report digests. Run the full reference and obtain an independent decision.

~~~sh
python -B tools/qualification/replay.py "$OUT/selected.json" "$OUT/corrected.json" "$OUT/decision.json" > "$OUT/recovery.json"
~~~

Follow [replay.recovery](../../tools/qualification/replay.py) for decision fields. Bind miss and correction to fingerprints of the complete comparison reports. Require the original ordered misses in covered, distinct builder and reviewer, verified full pass and both regression receipts. A recorded reinstatement leaves the original failure visible.

For a failed group or nightly, use [recovery.decide](../../tools/recovery/recovery.py) separately with the complete consumer-to-provider graph and a diagnostic budget fixed in advance. Hold ambiguous failures. Verify rebuilt survivors before review. Any branch action requires separate authorization.
