# PRE-010 performance targets

**Stage B · 31 December 2026 · Prospective objectives.** Measure seconds from a developer’s test request to the first actionable reviewed result. The median is the halfway point. The 95th percentile (p95) objective covers at least 95% of the fixed workload mix. Lower is better. The combined approach must meet both ceilings in **each** row and improve on a comparable baseline. These are engineering objectives fixed before optimization. Stage A supplied individual observations. It did not establish a median, a tail or a speedup.

| Pilot | Load | Median at most (s) | p95 at most (s) | Stage A observation (s) | Median budget below that observation |
|---|---|---:|---:|---:|---:|
| Inventory | Normal | **300** | **390** | 395.25¹ | 24.1% |
| Inventory | Peak | **330** | **450** | 399.48 | 17.4% |
| Print usage | Normal | **165** | **220** | 218.50 | 24.5% |
| Print usage | Peak | **200** | **280** | 271.43 | 26.3% |
| PC Sync | Normal | **150** | **215** | 215.59 | 30.4% |
| PC Sync | Peak | **200** | **305** | 289.77 | 31.0% |

¹ Inventory normal is supplemental. The reader flagged a temporary enqueue file and left its automatic total blank. The observer validated the final enqueue in the same scan. Independent review of the complete receipts found 395.250688 s from confirmed submission to delivery and a publication-to-receipt bound of 395.2506880–395.2953607 s. Preserve the warning, blank and bound. The percentage uses the confirmed submission mark.

## What anchors the numbers

All six foreground observations used `unstable` revision `f8429988686c68616d6a31072761d3d6e6bc0ace`, tree `55b22550e5e58bbfab837711182b7593a635e411`, on 31 December 2026 UTC. One matched change set per pilot, one observation per load, one connected day. The foregrounds exercised ordinary and contract obligations on the pinned descendant with synthetic fixtures. Inventory and Print also carried database and browser work. The matched runs reused 3,830 Inventory files, 3,935 Print files and 5,197 Sync files per participating host. This says little about a cold environment or the frequency of real changes. The separate candidate fixes were outside the timed tree.

| Pilot | Work held constant across the two observations | Observed peak exposure on Linux |
|---|---|---|
| Inventory provider | One Linux worker. 173 provider and consumer cases, 12 more database cases and 21 browser cases. Both stores, error translation, identity, replay and archived lookup. | 24.48 of 310.94 active seconds with both peers (7.9%). Only the first two phases overlapped all three workflows. |
| Print management usage | One Linux worker. 87 server and 24 audit cases including 23 browser interactions. Reports, enrollment, linking, scoped access, reconciliation, persistence and restart. | 25.13 of 146.44 seconds (17.2%), all in server work. Android also ran during the browser phase. |
| PC Sync slicer adapters | Linux and Windows together, 16 workers each. 260 guarded cases and two fresh packaged checks per host, covering both native export paths, discovery, compatibility and recovery. 262 Linux passes. Windows passed 260 with two documented Linux-only folder checks. | 25.28 of 25.28 Linux seconds with both peers, including 15.39 s outside named preparation steps. Windows determined completion. |

The original Print request failed at 97.87 s before staging. The 218.50 s result belongs to a separate request after a reviewed journal correction. The first Sync burst took 296.52 s including dispatch clarification. Its Server peer finished before Sync staged. Preserve this partial burst alongside the prospectively specified supplemental burst with a 69-case service peer and 3,629-case Android build. Across the eight batches, seven of eight foreground requests and all eight companions delivered success receipts. No peer or adverse attempt supplies an extra matched pair.

The controlled arrivals used a single Server lane, dual-host Sync and Android. Full continuous integration (CI) is much heavier. Across six historical 49-job arrivals from 25–30 December, workflow creation to last first-attempt job was 2,969–3,627 s, with three first-attempt failures. The four lighter 46-job Server windows still overlapped Linux reservations. Those times omit parts of the developer’s wait. Keep them separate from foreground observations. A fast pilot response cannot waive a required join, downstream check, full suite, nightly or release obligation.

## How the budgets add up

Charge work to the request’s critical path. Record queue acceptance, admission, start of staging, end of staging, launch, return and delivery. Split the launch into preparation and residual overhead, core checks, additional checks, and browser or build work. For paired hosts count the span from first start to final return once. Report each host separately and retain observed overlap, idle time and unidentified gaps. The last required return governs, even if it changes hosts.

The table allocates **seconds**, using **median / p95** in each cell. Each side sums horizontally to its own end-to-end ceiling. The allocations explain the design and help locate a miss. Only the total has a percentile target. Adding percentiles measured separately would give a misleading answer.

| Pilot and load | To queue | To admission | To stage | Staging | To launch | Prep and gaps | Core | Additional | Browser or build | To receipt | Total |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Inventory, normal | 20/32 | 15/23 | 9/16 | 2/3 | 1/1 | 3/4 | 36/40 | 12/14 | 194/245 | 8/12 | **300/390** |
| Inventory, peak | 22/40 | 18/35 | 12/24 | 2/3 | 1/1 | 3/5 | 40/45 | 13/16 | 209/266 | 10/15 | **330/450** |
| Print usage, normal | 20/32 | 15/23 | 9/16 | 2/3 | 1/1 | 2/3 | 34/40 | 0/0 | 74/92 | 8/10 | **165/220** |
| Print usage, peak | 26/40 | 24/42 | 14/26 | 2/3 | 1/1 | 3/4 | 40/46 | 0/0 | 82/106 | 8/12 | **200/280** |
| PC Sync, normal | 20/32 | 15/23 | 10/16 | 8/10 | 4/6 | 48/73 | 9/10 | 5/6 | 21/24 | 10/15 | **150/215** |
| PC Sync, peak | 22/38 | 18/32 | 15/26 | 9/11 | 4/6 | 65/115 | 14/16 | 6/7 | 32/36 | 15/18 | **200/305** |

Each “to” column starts at the preceding milestone. To queue includes submission and routing. To admission includes waiting for permission and capacity. To stage includes the operator handoff. Staging includes transfer. To launch covers the last stage return through first launch. To receipt includes remaining retrieval, independent review, reporting and observation. Preserve all setup and teardown. If embedded in a command, count them there once.

Core means provider or server checks for Inventory and Print, and guarded tests for Sync. Additional means the separate Inventory database phase or Sync smoke and packaged checks. Print’s database work is inside core. Its zero additional seconds omit no checks. The last launch component means browser work for the two Server pilots and native build for Sync. Include any required extra consumers in the elapsed time. For Inventory contracts include both standalone Sync legs alongside Server. Their elapsed time overlaps only where the runs actually overlap.

### Why these amounts are plausible

- **Routing.** Normal observations used 60.97–62.86 s to admission and 16.29–17.61 s more to first staging. The median plan allows 35 s plus 9–10 s respectively. This requires prompt handoffs using already prepared request details and verified availability. It keeps separate acceptance and release. Peak admission budgets are 40–50 s against 54.56–88.22 s observed. Staging keeps roughly the measured 1.44–1.73 s for Server and 8.18–8.33 s for matched Sync. No review, custody or isolation check may be skipped to recover time.
- **Inventory.** Browser commands used 249.44 and 257.04 s. Reaching 194 and 209 s requires about 55 and 48 s less work on that path, equivalent to 2.64 and 2.29 s per observed browser case. The design depends on avoiding repeated preparation and unrelated work while retaining independent state, drivers, widths and assertions. It leaves 48 and 53 s for provider and database work against 52.82 and 53.90 s observed.
- **Print.** Browser commands used 89.23 and 102.88 s. Allow 74 and 82 s, saving about 0.66 and 0.91 s per driven case. Core allows 34 and 40 s against 40.57 and 43.57 s. At peak, admission and handoff alone used 115.25 s. Bringing them to 64 s accounts for most of the intended reduction. Preserve mounted access, transaction and duplicate-debit evidence.
- **Sync.** Windows preparation used 73.77 and 122.84 s, including 56.80 and 100.83 s obtaining and preparing the runtime. The median allows 48 and 65 s including residual overhead. This requires eliminating about 27 and 59 s of repeated setup with verified compatible inputs. It retains 35 and 52 s for tests, build and package checks against 34.76 and 53.30 s. Linux launches took 24.14 and 25.92 s and ran concurrently. Neither platform can be waived.

### Tail allowance

Treat the right side of each split as a stress budget. Restore much of the measured work when expected savings fail to materialize and allow a slower handoff at the same time. The table shows the **additional seconds above the median budget**. It does not assume any probability for a particular delay.

| Pilot | Load | Through launch start | Inside launch | After launch | Total margin |
|---|---|---:|---:|---:|---:|
| Inventory | Normal | 28 | 58 | 4 | 90 |
| Inventory | Peak | 48 | 67 | 5 | 120 |
| Print usage | Normal | 28 | 25 | 2 | 55 |
| Print usage | Peak | 45 | 31 | 4 | 80 |
| PC Sync | Normal | 30 | 30 | 5 | 65 |
| PC Sync | Peak | 45 | 57 | 3 | 105 |

Inventory allows 245/266 s of browser work at the tail (normal/peak), close to the observed cost even if most savings disappear. Print allows 92/106 s on that path and 82 s for peak admission, near the 88.22 s observed. Sync allows 73/115 s for setup and gaps, absorbing most of a slow Windows runtime acquisition plus extra build time. Normal server routing still needs improvement. The budget still requires timely admission and progress for other work. If larger required scopes or slower preparations exceed the budgets, record the miss. Establishing feasibility under representative demand is part of qualification.

## Prospective validation

### Freeze the population before intake

Before the first submission, freeze the calendar cutoff, eligible workload definitions, reference versions, class weights, order, environment, resource limits, matching keys and planned analysis. Enroll consecutive independently needed requests through that fixed window. Log every arrival and any exclusion with its reason before the outcome. Preserve real submission order. Do not extend the window after inspecting a win or miss. No additional runs to fill cells, deliberate delays or artificial load.

Count one foreground parent once per comparison arm across all hosts, shards, retries, jobs and labels. Freeze the actual parent, diff, proposed and tested trees, initiating question, owner, consumers, exact obligations and witnesses independently of any proposed selection. Assign one pilot and one primary class, in order of precedence contract, database, browser, ordinary. Preserve other tags. Keep ambiguous ownership and incompatible bundles in a separate register with full obligations. Keep real changes, controlled scenarios, focused diagnostics and full integration traffic distinguishable. Do not pool the Stage A timing examples into the validation sample.

Use the same fixed challenge mix at each load in each arm. Entries below are **shares out of six**. There are ten applicable pilot/class cells per load. Report actual intake frequencies too. Verify that workload, trigger, resource and cache conditions are representative before claiming general applicability.

| Pilot | Ordinary | Contract | Database | Browser | Existing foreground checks |
|---|---:|---:|---:|---:|---|
| Inventory | 2 | 2 | 1 | 1 | Full Server, including its combined Linux Sync checks. Contract requests also require both standalone Sync legs. |
| Print usage | 2 | 2 | 1 | 1 | Full Server. Retain provider, actual mounted consumer, database, recovery and browser obligations. |
| PC Sync | 3 | 3 | — | — | Both full standalone platform legs, guarded suites, builds and package checks. |

Keep separately triggered downstream obligations and record expanded bundles separately. Never drop required work to fit the reference. Full Server at the pin comprised 32 regular and 12 browser shards, other suites and a dependent join. Preserve actual caps, dependencies and cancellation rules. Integration and release durations remain separately visible. A required foreground leg always counts through its reviewed result. Competing work affects actual waits. Never wait for a pressure-only companion to end the foreground clock or count that companion as another sample.

- **Normal** requires no competing booking, ready backlog, planned rival or outside runner on either host across the request through retirement. Keep evidence from before submission, including wait and exposure gaps.
- **Peak** offers Server, both standalone Sync legs as one workflow, and Android together, with one foreground filling its own workflow or workflows once. The reference at the pinned revision offered 46 Server jobs including the dependent join, two Sync jobs and one Linux Android job with 24 Gradle workers. At two seconds, 15 Linux jobs and one Windows job were active and 32 jobs waited in the retained burst. Replicate offered demand, entitlements and dependencies. Allow actual starts and queueing to vary. Record admission skew, waits, per-peer and simultaneous command overlap by host, useful work excluding preparation, foreground share, interruptions and peer progress. Require evidence of concurrent useful work on the contended host. Retain partial, contaminated and unknown exposure under original intent, report them separately and show their effect on the decision. A booking alone cannot prove competition. The narrower Stage A bursts cannot substitute for this full challenge.
- Match platform and tool builds, fixture versions, isolated mutable state, real dependencies, storage modes, browser engine and widths, worker entitlements and prior input availability. The reference uses prepared dependencies and reusable base objects. Report actual hits and misses, transfer, rebuild, prewarming and any cost shifted outside the interval. Separate cold, mixed and unknown starting conditions. A miss after enrollment stays in that cohort.

### Keep the endpoint and coverage fixed

Use one uninterrupted monotonic observer from the mark immediately after atomic request publication through validation of the first delivered actionable result. Retain the publication bracket separately, identity, frequency, exact request, attempt, actors, addresses, enqueue, admission, phase marks, final receipts, observation windows and gaps. Use the same 14,400 s observation cutoff in every arm. Job deadlines remain unchanged. Never subtract polling time, combine different host clocks, infer delivery from a job exit or restart an uncertain submission.

A success requires all obligated results, collected IDs, exits, platform evidence, explained skips and independent review. An actionable failure requires the actual revision, host, failing step or case, expected and observed behavior, evidence, owner and next action. Record first failure promptly, even while other work continues. Preserve full disposition, time to successful completion and cleanup separately. Keep all attempts linked. A later correction cannot replace the first outcome.

| Arm | Selection | Infrastructure | Decision |
|---|---|---|---|
| A | Existing | Existing | Matched reference |
| B | Selective | Existing | Measure selection alone against A |
| C | Existing | Optimized | Measure infrastructure alone against A |
| D | Selective | Optimized | Improve on A and meet all twelve ceilings |

Arm letters are independent of project stages. This document changes no test path. Until independently qualified, keep full existing coverage. Later comparisons must reconcile each proposed omission against a full reference. Preserve all mandatory downstream and broader checks. Unknown edges require full coverage and a consistency failure. Verify reuse against source, dependencies, environment, test definitions and obligations. Track failures, retry cost, starvation and loss of coverage. None can buy a passing result.

Match the same work and demand across arms. Balance the six B/C/D orders by a precommitted shuffle within each pilot and load, rotating across classes and days. Preserve initial A. Document calendar drift and any independently required contemporaneous control. Never rerun an unfavorable A or silently change the benchmark.

## Count failures and quantify uncertainty


### Denominators

Show submitted, admitted, started, delivered, successful, failed and incomplete counts with reasons by arm, pilot, load and class. Report refusals, cancellations, skips, timeouts, unmatched inputs, late results and corrected work. Use all enrolled parents for first-action analysis, retaining actionable failures at actual times. Separately report successful requests and paired results on IDs successful in every arm. An early refusal cannot establish a gain. Require the direction and target decision to survive the successful-pair comparison. Report failure and missing rates against A and investigate any worsening before claiming improvement.

### Ranks

Within each pilot, load and arm, weight each enrolled parent by the class table entry divided by six and then by the number enrolled in that class. Recompute counts within a separately labelled subset. Sum weights in elapsed-time order. Take the first value reaching 50%, averaging it with the next value if cumulative weight equals exactly half. Use exact fractions for rank boundaries. Take the first reaching 95% without interpolation. For equal weights this gives the middle rank or mean of the middle two, and rank `ceil(0.95 × n)`. Report raw class results, fixed-mix results, ranges, platform and cache breakdowns and paired differences. Compare arms by differences of matching quantiles, with seconds and percentage of A. A quantile of individual differences answers a different question.

### Support

At first occurrence in each of the 20 cells, verify scope, custody, reviewer independence, environment, resource use, exposure and feasibility. Do not decide gains at this point. At 60 balanced requests for one pilot at one load per arm, the two Server mixes each have counts 20/20/10/10 and Sync has 30/30. Ranks are 30 and 31 for the median and 57 for p95, leaving just three observations above that rank. Even 60 independent continuous draws have about a 4.6% chance of missing the upper 5% entirely. This illustrates tail risk. Neither 60 per row nor 360 overall is a quota or proof of precision. Actual support depends on independent blocks. Missing required cells, a tail supported by a single independent block or sparse data that cannot distinguish a gain leave the decision open.

### Incomplete timing

For sensitivity only, bound an unobserved endpoint below by the last confirmed waiting time, or zero if unknown, and above by infinity. Use known timing brackets for uncertain receipts. Keep missing values empty in the record. Recompute ranks at both bounds, including unfavorable treatment versus favorable reference. Show original-intent and verified-load analyses together. An absent comparison arm or mandatory witness cannot establish a pass. No favorable exclusion of an interrupted or slow attempt.

### Connected blocks

Across the whole register, join observations sharing a UTC submission date, a nonempty incident ID or a nonempty matched-request ID. Take the transitive closure even across pilots, loads and arms. Never join on a blank ID. Report contributing block counts and weights, the effective count (one divided by the sum of squared normalized block weights) and sensitivity to leaving each block out. Resample whole connected blocks jointly, with replacement, drawing the original number of blocks each time. Use 10,000 draws, seed `30122026`, the same draws across arms and fixed class shares within each replicate. Preserve block multiplicity. Record the generator, block order and sampled indices for reproduction. If a required stratum disappears, count that replicate as unbounded in the unfavorable direction for each limit. Do not silently redraw.

### Decision

Use the 2.5th and 97.5th percentiles of the resampled estimates (ordered draws 250 and 9,750) as pointwise 95% intervals. For each pilot and load, require the upper bound on treatment minus A to be below zero for the median and p95 in each of B, C and D. Require D’s median and p95 and their upper bounds to be at or below the stated ceilings. If missingness, timing uncertainty, a single block, workload mismatch or calendar drift can reverse the decision, report it unresolved. Do not infer a joint confidence level from separate intervals. No aggregate can rescue a miss.

### Exceptions

Investigate every failure, the slowest 5% including ties, points outside the quartiles by more than 1.5 interquartile ranges within comparable cells, and paired reversals that cross a ceiling or reverse the comparison after allowing for observation uncertainty. Trace queue, preparation, handoffs, cache, retries, execution and delivery. Keep causes unknown where necessary. Never trim, cap, reweight after outcomes, relax targets or stop on favorable results. Stop affected sampling on one demonstrated systemic integrity breach or two independent recurrences of the same unexplained capture, environment or load mismatch. Preserve original records, correct the cause and require independent review before prospective resumption.
