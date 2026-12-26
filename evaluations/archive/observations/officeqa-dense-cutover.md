# Full-corpus dense search after cutover

This diagnostic uses 3,901,463 replacement passages, 408 tenant-scoped filter
variants of 90 questions, and the frozen vectors. It scores citation recall
at 20 after retrieving up to 100 candidates per channel. The older 90-question
unfiltered results have a different denominator.

The matched runs used four Linux arm64 vCPUs, 8 GiB RAM, direct writable
volumes and a 6,000 read IOPS cap. The shared Antfly index used four-bit
cosine HBC, server-enforced row policies, API keys, a 256 MiB hot posting
budget and precomputed vectors. The PostgreSQL pipeline used
tenant-partitioned HNSW and row-level security. The physical layouts differ.
Each column reflects one build and run. These results do not isolate the
effect of an individual code change.

## First scored pass

| Metric | Antfly `3740d46900` | Antfly `eb990cbed9` | PostgreSQL |
| --- | ---: | ---: | ---: |
| Ready from first replacement write (s) | 4,132.57 | 4,200.50 | 6,444.47 |
| Skipped scheduled reads during replacement | 0 | 0 | 5 |
| Active-index p95 during replacement (ms) | 153 | 158 | 797 |
| Lexical recall@20 | 13.69% | 13.82% | 6.17% |
| Dense recall@20 | 25.98% | 26.09% | 21.95% |
| Hybrid recall@20 | 28.95% | 28.32% | 20.22% |
| Lexical p95 (ms) | 201 | 286 | 3,178 |
| Dense p95 (ms) | 2,444 | 3,876 | 795 |
| Hybrid p95 (ms) | 1,853 | 1,806 | 3,480 |

The post-cutover sequence ran lexical, dense, then client-fused hybrid.
Hybrid issued both requests sequentially. The cache could therefore change
between modes. None of the scored arms returned ineligible pages.

For the two Antfly runs, the paired change in dense recall was +0.114
percentage points (95% interval −1.301 to +1.589). The hybrid change was
−0.630 points (−2.525 to +1.165). The intervals resample 90 questions
with replacement 5,000 times, retaining all variants of each question and
weighting variants equally. These intervals describe query variation,
not variability between index builds. Only 39 of the 408 dense page lists
were identical across the two separately built indexes.

## Repeating the default search on the same index

The later Antfly run acknowledged all replacement rows after 4,171.45 s.
Both indexes reached their expected counts 29.04 s later. All 8,401
scheduled reads of the original 290,936-row index completed with eligible
results during replacement. Shutdown took 0.97 s. After startup the server
responded at 0.48 s and both ordered recovery probes passed by 10.14 s.

| Dense pass | Median (ms) | p95 (ms) | p99 (ms) | Container read operations | GB read |
| --- | ---: | ---: | ---: | ---: | ---: |
| First post-cutover | 1,296 | 3,876 | 5,209 | — | — |
| After restart, first | 586 | 1,086 | 1,573 | 561,874 | 4.34 |
| After restart, second | 512 | 750 | 1,183 | 287,040 | 1.72 |
| After restart, third | 482 | 598 | 628 | 19,345 | 0.14 |

All three repeats returned exactly the same 408 ordered page lists as the
first scored pass. They used the original queries in the original order
and default search effort. The third pass read about 97% fewer bytes than
the first repeat. No matched warm PostgreSQL pass was measured. The warm
timings cannot replace the first-pass comparison.

In a 30-second sample during the second repeat, 59,026 of 69,474 issued
device reads mapped to posting segments. Those reads transferred 241.77 MB,
an average of 4 KiB per operation. Vector blocks accounted for 6,549 reads,
other table files for 2,441, other vector files for 194 and text for 73.
The remaining 1,191 requests could not be assigned to one stable extent.
File class alone cannot establish which primary reads were for projection.

The server's anonymous resident memory was around 5.7 GiB after ingestion
and about 1.5 GiB early in the first repeat after restart. The container's
anonymous memory rose to roughly 2.75 GiB by the third repeat. This
correlates with increased room for cached files. The restart also changed
the runtime caches and background activity, so the observation alone does
not identify an allocator leak or the cause of the first-pass tail.

## Search effort on the retained shared index

After the three default passes, we tried nine settings from 0.20 through
0.50 on 81 variants. We selected 0.46 for comparison with 0.50 on 327
held-out variants. Splitting by question kept variants of a question
together. The following results include both calibration and held-out
variants only where indicated.

| Effort | Held-out recall@20 | Held-out interleaved p95 (ms) | Serial recall@20, all 408 | Serial p95 (ms), all 408 |
| --- | ---: | ---: | ---: | ---: |
| 0.50 | 26.38% | 579 | 26.09% | 518 |
| 0.46 | 26.55% | 577 | 26.17% | 538 |

For 0.46 minus 0.50, the paired 95% interval spans −0.69 to +1.14
percentage points for recall and −1.50% to +1.28% for the relative change
in p95. The bootstrap resamples held-out questions 3,000 times. Each
setting reproduced all 408 of its own ordered page lists in a separate
serial pass, with 0.46 running first. These are warm measurements. They
give no clear latency advantage to the lower effort setting.

Four profiled requests at 0.50 had medians of 565 ms for the database
request and 20 ms for HBC search. The original profile omitted the time
spent deriving search constraints. Four paired projection probes had
median client times of 565 ms for IDs alone and 561 ms with pages.
These small diagnostic samples cannot attribute the cold first-pass tail.

## Controlled posting refill

Use `retained_posting_ab.compare` with the stopped, archived test
database, pinned image, original dense rankings, judgments and frozen
query vectors on the private host. Keep its credentials local. The
procedure starts one diagnostic container at a time. The fixed sample takes
positions ⌊408i / 48⌋ for i from 0 through 47. Each arm probes the last
selected query once before timing. It runs the sample twice, then again
after targeted memory reclamation. All three passes require the authorized
candidate set, identical ordered IDs and pages for up to 100 candidates
across runs and the original ordered top 20 distinct pages.

The host preparation callback requests Linux `POSIX_FADV_DONTNEED` on
closed posting files in the stopped volume only. The pressure callback
requests the smaller of 1.5 GiB and one third of the diagnostic container's
current memory from its own cgroup v2 `memory.reclaim` file. Record actual
memory before and after. Both mechanisms depend on kernel cache state.
The remaining files can be warm across restarts. Reads are cgroup device
operations for the whole server during the pass. Runs use the same 6,000
read IOPS cap. These controlled measurements do not reproduce the original
post-ingestion cache state.

### Retained results on `eb990cbed9`

We repeated the four configurations in reverse order. Each pair below
shows the first run followed by its repeat. Times are nearest-rank p95
across 48 calls. The read counts and decimal MB cover the last pass.

| Refill | Sample | First p95 (ms) | Repeat p95 (ms) | After reclaim p95 (ms) | Reads after reclaim | MB after reclaim |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Off | Off | 906 / 763 | 700 / 730 | 1,379 / 827 | 108,494 / 95,488 | 598 / 409 |
| On | Off | 809 / 721 | 609 / 583 | 684 / 625 | 64,588 / 50,278 | 953 / 588 |
| On | On | 742 / 774 | 600 / 645 | 607 / 667 | 62,564 / 55,234 | 743 / 626 |
| Off | On | 741 / 720 | 630 / 568 | 1,106 / 1,103 | 129,881 / 106,991 | 688 / 455 |

Across 1,152 timed calls the ordered candidates agreed for each query,
the top 20 page lists matched the full run and every hit passed the
eligibility check. Sampling has no effect in the code when refill is off.
The spread between those controls illustrates run variability. The
observed drop in cgroup memory ranged from 1,148 to 1,528 MiB.

After reclaim, all four runs with refill used fewer read operations and
had lower p95 than any run without it. The byte counts show the cost of
reading wider ranges. First-pass results overlapped, and the comparison
did not establish a consistent advantage for sampling. These results
apply to restarted containers on the retained shared index. The original
3,876 ms first-pass p95 remains the result for the uninterrupted migration.

## Full migrations with tenant tables and posting refill

We repeated the migration twice. The first repeat gave each tenant a
separate replacement table on `eb990cbed9`. The second used a shared
replacement table on `2b867dea36` with posting refill and idle cache
reclamation enabled. Both retained the 256 MiB hot posting budget and
default search effort of 0.50. Each column represents one independent
build of all 3,901,463 passages under the same resource limits.

| Metric | Shared control | Tenant tables | Shared with refill and reclamation |
| --- | ---: | ---: | ---: |
| Ready from first replacement write (s) | 4,200.50 | 5,167.30 | 4,788.68 |
| Ready after last write (s) | 29.04 | 7.27 | 6.61 |
| Write p95 / max (ms) | 241 / 1,463 | 279 / 47,700 | 286 / 2,189 |
| Scheduled reads completed | 8,401 | 10,335 | 9,578 |
| Active-index p95 / p99 during replacement (ms) | 158 / 353 | 224 / 445 | 164 / 375 |
| First lexical p95 (ms) | 286 | 144 | 173 |
| First dense p50 / p95 / p99 (ms) | 1,296 / 3,876 / 5,209 | 1,497 / 2,298 / 2,699 | 990 / 1,521 / 2,352 |
| First hybrid p95 (ms) | 1,806 | 2,206 | 1,618 |
| Lexical recall@20 | 13.82% | 13.82% | 13.69% |
| Dense recall@20 | 26.09% | 26.71% | 26.72% |
| Hybrid recall@20 | 28.32% | 29.59% | 29.39% |
| Both recovery probes verified (s) | 10.14 | 12.73 | 13.11 |

All scheduled reads completed with eligible, nonempty results. All three
filtered passes per run covered 408 variants with zero ineligible hits.
Both recovery probes preserved their ordered pages. With refill and
reclamation, first-pass dense p95 fell 61% relative to the shared control
and remained above PostgreSQL's 795 ms. Time to readiness increased 14%.
These runs changed both the build and the configuration, so the differences
cannot be attributed to one switch.

For the shared repeat we set `ANTFLY_EXPERIMENT_REFILL_EVICTED_POSTINGS=1`,
`ANTFLY_EXPERIMENT_SAMPLE_POSTING_RESIDENCY=0` and
`ANTFLY_EXPERIMENT_POST_INGEST_RECLAIM=1`. The first dense pass took 440 s.
Its 21 cgroup samples covered 404 s. Anonymous memory rose from 4.96 to
5.07 GiB and peaked at 5.08 GiB. The cgroup recorded 787,820 major faults
and 2,082,840 file refaults over that interval. The server logs contained
no per-cache memory samples, so the amount released by each cache is unknown.

After restart, the shared repeat returned the same 408 ordered page lists
on each of three passes. Dense p95 was 1,180, 884 and 593 ms, respectively.
In a subsequent warm serial sweep, effort 0.46 gave 24.85% recall@20 at
755 ms p95, versus 26.72% at 720 ms for 0.50. These measurements concern
the same retained index and do not replace first-pass timings.

## Reproducing the first-pass measurements

Run the full matched driver with `--engine antfly --memory-timeline`.
Keep the original ranking file timestamps and the trial's own private
memory samples together. Use `--antfly-tenant-tables` only in a separate
partitioned trial. The optional `--postcutover-effort` diagnostic follows
the scored pass and restart check.

```sh
python3 matched_passage_report.py "$run" --resident "$run/1-antfly/resident.jsonl"
```

The report records each channel's first filtered pass across 408 variants
and checks eligibility separately from scheduled traffic. The memory
summary covers samples between completion of the lexical ranking file
and completion of the dense ranking file. It excludes later hybrid
queries and restart. Use the original files on the benchmark host.
A file copy can change those timestamps. Sampling runs every 20 seconds.
The report rejects gaps over 42 seconds, insufficient coverage and
decreasing cumulative counters. Fault and refault counts cover the
sampled portion of the pass for the whole cgroup. They include any
concurrent maintenance. File cache and anonymous bytes describe residency,
and neither counter identifies the owner of an allocation.

## Retained ordinal comparison

Run `retained_posting_ab.compare` on the private host with
`ordinal_ab=True`, `limit=408`, and no artificial pressure callback.
Use a verified backup of the completed shared database, a disposable
retained volume, the original frozen inputs and the 408 filtered
rankings from that same build. Supply the same posting preparation
callback as in the refill experiment. The driver omits search effort,
uses tenant API keys and restricts each candidate to the authorized
documents. Keep the original credentials and all sample files private.

Use a single pinned image with support for
`ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES`. Run with the switch off,
on, on and off, with one process at a time. Posting refill and idle
reclamation stay enabled in every arm. Residency sampling stays off.
Each arm checks coverage and one probe before timing two passes over
the same 408 variants in order. The driver checks the ordered candidate
IDs and pages against the first pass and the top 20 distinct pages
against the original filtered ranking. Keeping both checks distinguishes
identical page recall from identical ordered candidates.

After timing, 24 profiled requests per arm record the snapshot route
count and ordinal lookup time when available. A snapshot route alone
does not prove a batch used a range scan. Use
`retained_posting_ab.summarize_ordinals` on the completed output directory
for aggregate results. Compare p50, p95, p99, peak latency, cgroup reads
and bytes for the first and repeat passes separately in both run orders.
These restarted processes cannot establish performance immediately after
ingestion in the original serving process.

### Retained results on `5183026dff`

We verified the archive of the shared `2b867dea36` build against the
stopped database, then reused the original volume for all four runs.
Each row covers one pass of 408 timed searches. Bytes are decimal GB.

| Run | Ordinal ranges | Pass | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Device reads | GB read |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Off | First | 638 | 846 | 1,697 | 3,476 | 382,345 | 4.576 |
| 1 | Off | Repeat | 529 | 615 | 660 | 1,678 | 100,827 | 1.553 |
| 2 | On | First | 561 | 721 | 899 | 1,362 | 270,477 | 3.169 |
| 2 | On | Repeat | 596 | 649 | 665 | 915 | 117,517 | 1.663 |
| 3 | On | First | 620 | 709 | 891 | 3,577 | 290,246 | 3.270 |
| 3 | On | Repeat | 593 | 660 | 775 | 862 | 52,684 | 0.822 |
| 4 | Off | First | 788 | 1,034 | 1,269 | 1,757 | 554,503 | 5.272 |
| 4 | Off | Repeat | 767 | 1,396 | 1,470 | 4,058 | 782,657 | 6.614 |

All 3,264 timed searches and 96 profile probes passed the eligibility,
ordered candidate and original page checks. Each probe used the snapshot
route and reported the time spent resolving ordinals. The p95 of those
times was 589, 532, 604 and 736 ms in run order.

Both enabled first passes used fewer reads and had lower p95 than either
control. Repeat results were mixed. In the first pair, enabling ranges
increased repeat p95 by 5.5%. The final control repeat recorded 634,662
major faults and 1,491,706 file refaults, compared with 34,033 and 362,005
in the first control repeat. The final repeat also started with 2,966 MiB
of file cache versus 4,310 MiB in the first repeat. The cause of that
variation remains unresolved. Two runs per setting give limited evidence
about steady-state performance.

## Combined defaults on `9db5685bb0`

The v0.3.x trial used a fresh shared four-bit index and the same matched
VM, input, schedule and 256 MiB hot posting budget. We checked the running
image against the stripped ReleaseFast build. The environment omitted
`ANTFLY_EXPERIMENT_POST_INGEST_RECLAIM`,
`ANTFLY_EXPERIMENT_REFILL_EVICTED_POSTINGS`,
`ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES` and
`ANTFLY_EXPERIMENT_SAMPLE_POSTING_RESIDENCY`. The first three default to
enabled on this Linux build. Sampling defaults to disabled.

The final write completed at 5,114.03 s. Both replacement indexes reached
3,901,463 rows at 5,127.02 s, or 761 rows/s through readiness. All 10,255
scheduled reads completed with eligible, nonempty results. Across baseline
and migration through cutover, the container issued 21,059,256 reads
(152.56 GB) and 427,063 writes (128.17 GB) on the capped device.

| Operation | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Recall@20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Replacement batch write | 132 | 292 | 409 | 2,718 | — |
| Scheduled active read | 63 | 157 | 457 | 1,156 | — |
| First lexical pass | 130 | 216 | 275 | 2,145 | 13.69% |
| First dense pass | 1,129 | 1,901 | 2,209 | 5,413 | 26.16% |
| First hybrid pass | 923 | 1,050 | 1,167 | 8,313 | 28.28% |

Each scored pass covered 408 variants with zero ineligible hits. Dense
p95 exceeded the PostgreSQL measurement of 795 ms. The first dense pass
took 482 s. Its 23 memory samples covered 443 s, with 5.29 GiB peak
anonymous memory, 1,188,401 major faults and 2,468,275 file refaults.
Initial dense p95 and major fault counts were higher than on `2b867dea36`.
The underlying code and independently built index changed between runs.

Dense recall changed by −0.56 percentage points from `2b867dea36`
(95% interval −2.71 to +1.49), and by +0.07 points from `eb990cbed9`
(−2.04 to +2.19). We drew 5,000 paired bootstrap samples of the 90
questions with replacement using Python's `random.Random(20261222)`,
retaining each question's variants and weighting all variants equally.
These intervals describe variation across questions in the measured runs.

Recovery verified both index counts and both ordered page probes by
10.75 s. Three repeated dense passes at the default effort matched all
408 original page lists on each pass. Their p95 latencies were 1,002,
901 and 998 ms. The 593 ms third pass from the earlier run did not recur.

### Ordinal ranges on the same build and index

After archiving the completed database and verifying it against the stopped
volume, we ran the retained comparison on that volume with the same
`9db5685bb0` image. Runs 1 and 4 set only
`ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES=0` among the four switches
listed above. Runs 2 and 3 left all four unset. The posting preparation,
408 variants, tenant credentials, projection and order checks were the
same as in the earlier retained comparison. We started a fresh process for
each run. The repeat used that same process.

| Run | Ordinal ranges | Pass | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Device reads | GB read |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Off | First | 884 | 1,038.4 | 1,994 | 5,446 | 357,128 | 4.363 |
| 1 | Off | Repeat | 850 | 1,016.4 | 2,248 | 4,544 | 189,759 | 2.298 |
| 2 | Default | First | 710 | 897.6 | 961 | 1,314 | 328,269 | 3.567 |
| 2 | Default | Repeat | 607 | 684.0 | 850 | 962 | 127,256 | 1.541 |
| 3 | Default | First | 627 | 795.4 | 876 | 3,105 | 349,988 | 4.174 |
| 3 | Default | Repeat | 659 | 753.1 | 844 | 992 | 110,211 | 1.559 |
| 4 | Off | First | 700 | 829.8 | 907 | 3,594 | 393,677 | 4.538 |
| 4 | Off | Repeat | 715 | 861.1 | 992 | 2,320 | 224,915 | 3.129 |

The default used fewer reads and bytes and had lower p95 in both adjacent
pairs on both passes. First-pass p95 fell 13.6% in the first pair and 4.1%
in the second. The absolute first-pass latencies overlapped across runs.
All 3,264 timed searches and 96 profile probes returned the same ordered
candidates and eligible pages. Each profile reported the snapshot route.
The p95 time resolving ordinals for the 24 probes per run was 838, 529,
527 and 654 ms in run order. These four runs support using bounded range
reads on this retained index. They do not isolate the contribution of
range reads to the first dense pass immediately after ingestion.

## Reopened shared index with merged range reads

We reopened the archived four-bit database of 3,901,463 passages on the
4-vCPU, 8-GiB VM at 6,000 read IOPS. Each run started a fresh process,
checked index coverage and one dense query, then issued two serial passes
of the same 408 variants. Each response had to preserve candidate order
and page projections, satisfy the request's eligibility set and reproduce
the reference top 20 pages. The first pass includes storage warm-up after
the startup probe. It cannot establish latency immediately after ingestion.

With v0.3.x `cd8457f071`, runs 1 and 4 disabled snapshot ordinal ranges.
Runs 2 and 3 used the merged default. We kept the 256 MiB hot posting
setting and replay configuration fixed. Each row reports a separate run.

| Run | Ranges | First p50 / p95 / p99 (ms) | Repeat p50 / p95 / p99 (ms) | First / repeat device reads |
| ---: | --- | ---: | ---: | ---: |
| 1 | Off | 735 / 1,018 / 2,499 | 611 / 703 / 817 | 557,568 / 151,483 |
| 2 | On | 616 / 757 / 1,133 | 575 / 645 / 674 | 377,275 / 108,594 |
| 3 | On | 590 / 711 / 858 | 615 / 725 / 763 | 338,260 / 86,199 |
| 4 | Off | 690 / 817 / 1,066 | 644 / 772 / 823 | 385,007 / 153,869 |

Enabling ranges reduced p95 and physical reads in both adjacent pairs on
each pass. The 24 subsequent probes in each run all used a snapshot. Their
p95 ordinal resolution times were 581, 499, 586 and 724 ms in run order.
The merged binary did not report per-request cache hits.

## Sharing verified ordinal mappings between selections

On v0.3.x `bbcb2bde8e`, the second comparison kept ranges enabled and
changed only `ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS`. The window
cache stores verified ordinal-to-vector mappings for one pinned snapshot
and index. The filter still determines eligibility on every request.
Use `compare(..., limit=408, window_ab=True, check_effort=True)` and
`summarize_ordinals(out, windows=True)` in `retained_posting_ab.py`.
The order ends with windows enabled so a separate search-effort comparison
can run in that process after all four timed runs.

| Run | Windows | First p50 / p95 / p99 (ms) | Repeat p50 / p95 / p99 (ms) | First / repeat device reads |
| ---: | --- | ---: | ---: | ---: |
| 1 | On | 282 / 787 / 1,266 | 186 / 608 / 639 | 412,866 / 102,975 |
| 2 | Off | 573 / 719 / 1,273 | 619 / 770 / 981 | 400,019 / 199,529 |
| 3 | Off | 645 / 749 / 1,021 | 582 / 701 / 780 | 408,096 / 149,134 |
| 4 | On | 252 / 817 / 1,198 | 105 / 689 / 803 | 386,216 / 93,114 |

Windows reduced repeat device reads by 48% and 38% in the two pairs.
First-pass reads changed in opposite directions. First-pass p95 rose 9.5%
and 9.0%, despite lower median latency. Repeat maxima with windows were
4.32 and 6.74 s, versus 1.10 and 1.16 s with the control. These results
support keeping windows experimental.

Anonymous resident memory at the end of the repeat pass was 2,875 and
2,931 MiB with windows, and 3,053 and 2,929 MiB without. The LSM cache
reported 1,733 MiB used after profiling on every run. These samples do
not establish how much construction memory survives ingestion.

The 24 profile requests per run asked for 9,281,999 mappings in total per
run. Window mode reused 5,464,320 and 4,012,544 of them (58.9% and 43.2%).
Both controls reported zero hits for these probes. The counters do not
separate compact from aligned pages on this revision. Across both four-run
comparisons, all 6,528 timed queries and 192 profile probes passed the
eligibility, projection and ranking checks. Candidate identity was checked
within each comparison. The page reference was common to both.

For each comparison we paired adjacent runs, divided the enabled p95 by
the disabled p95 and took the geometric mean of the two ratios. Resampling
the 90 questions with replacement 3,000 times, keeping all variants and
the same draw for all four runs, gave the following percentile intervals.
They describe question mix conditional on these runs. Two pairs cannot
characterize run-to-run variation across machines or storage states.

| Setting | Pass | Paired p95 change | 95% interval |
| --- | --- | ---: | ---: |
| Ranges | First | −19.6% | −36.8% to −16.6% |
| Ranges | Repeat | −7.3% | −8.4% to −5.0% |
| Windows | First | +9.3% | +0.7% to +18.2% |
| Windows | Repeat | −11.9% | −16.4% to −9.2% |

After the last timed window run, we replayed each variant at the default
effort (0.50) and the previously selected 0.46, rotating request order.
At 0.50 the dense p95 was 796 ms and citation recall@20 was 26.16%.
At 0.46 they were 808 ms and 26.41%. All 816 requests returned eligible
results. The paired 95% intervals spanned zero for both the p95 change
(−2.5% to +4.7%) and recall difference (−0.86 to +1.59 percentage points).
The effort comparison does not support changing the default.

## Choosing a representation for overlapping filters

On v0.3.x `7089cf3e6b`, we compared eleven settings on the same reopened
four-bit index. The Linux binary used ReleaseFast with symbols stripped.
The experiment used the same 6,000 read IOPS limit, four vCPUs, 8 GiB of
RAM and default search effort of 0.50. Each setting started a new server.
The first and second timed passes used the same 96 evenly spaced positions
in the frozen 408-request schedule. We then collected detailed profiles on
24 requests. The profiles describe the cache after both passes. They cannot
establish hit rates during the first pass.

The control kept snapshot range reads and the 256 MiB posting allowance.
The window experiment caches individual mappings within aligned spans of
1,920 ordinals. The density test divides requested positions by their
ordinal span, which can differ from the fraction of eligible documents in
the corpus. Sparse selections keep compact pages keyed by the ordered
selection. Expanded windows lower the threshold from 1/8 to 1/16.
Partial fills fetch just the missing positions in a window. The alternate
placement probes two slots. The memory experiments change the maximum
mapping page capacity or reduce the LSM cache hard limit by 128 MiB.
These are limits on admission. They do not reserve the entire allowance.

To reproduce the screen, pass `limit=96` and the following
`identity_arms` to `compare` in `retained_posting_ab.py` on the private host.

```python
identity_arms = [
    "windows", "expanded", "compact64", "two-way", "partial", "shift",
    "compact128", "partial128", "control", "shift-posting", "partial64",
]
```

Each setting ran once in the screen. Run order, cache state and the small
number of observations in the tail can affect the ordering. We use these
runs to select a configuration for a separate paired comparison.

| Configuration | First p50 / p95 (ms) | Repeat p50 / p95 (ms) | First / repeat device reads | Mappings reused in probes | Mappings in aligned windows |
| --- | ---: | ---: | ---: | ---: | ---: |
| `windows` | 391 / 916 | 114 / 572 | 155,851 / 25,720 | 88.4% | 0% |
| `expanded` | 199 / 818 | 82 / 91 | 95,570 / 3,447 | 100% | 100% |
| `compact64` | 211 / 779 | 79 / 147 | 79,562 / 24,818 | 50.1% | 0% |
| `two-way` | 290 / 801 | 196 / 749 | 78,482 / 21,967 | 70.8% | 0% |
| `partial` | 296 / 843 | 84 / 636 | 165,552 / 25,439 | 100% | 100% |
| `shift` | 208 / 805 | 87 / 146 | 110,457 / 38,135 | 67.8% | 100% |
| `compact128` | 196 / 741 | 89 / 160 | 87,819 / 38,187 | 50.1% | 0% |
| `partial128` | 199 / 900 | 142 / 736 | 127,264 / 93,019 | 100% | 100% |
| `control` | 685 / 1,001 | 603 / 743 | 141,293 / 78,066 | 0% | 0% |
| `shift-posting` | 202 / 1,101 | 81 / 592 | 194,636 / 24,700 | 100% | 100% |
| `partial64` | 208 / 752 | 86 / 569 | 136,606 / 66,988 | 100% | 100% |

The two compact settings keep the 1/8 threshold at 64 or 128 MiB. The
two-way setting tests alternate placement at 32 MiB. The partial settings
use the lower threshold and 32, 64 or 128 MiB. Both shift settings use
64 MiB and partial fills. Only `shift-posting` allows 320 MiB of hot
postings. The measured LSM occupancy stayed near 1,286 MiB even when the
soft limit fell from 1,733 to 1,621 MiB.

All 2,112 timed responses and 264 profiles passed the scope, projection
and ordered-result checks. Each group of probes requested 9,281,999
mappings. The original threshold routed every profiled mapping to compact
pages. At the lower threshold every profiled mapping used an aligned
window. None of the probes recorded partial reuse. The probes do not
cover the initial cache fills. The 64 and 128 MiB partial runs both had
repeat maxima above four seconds despite complete reuse in later probes.

We chose `expanded` for confirmation because it had the lowest repeat p95
and fewest repeat reads with the original 32 MiB capacity. The 128 MiB
compact configuration had the lowest first-pass p95. Neither observation
establishes a population ranking of the configurations.

## Full comparison of expanded windows

Use `compare(..., limit=408, identity_arms=["control", "expanded", "expanded", "control"])`
and `summarize_identity` with that sequence. The control used the default
ordinal path with snapshot range reads. The treatment enabled window caching
**and** the 1/16 density threshold. The difference includes both changes.
Both used the original mapping budget, one placement, no partial fills,
the same 256 MiB posting allowance and unchanged LSM limits.

| Run | Setting | First p50 / p95 / p99 (ms) | Repeat p50 / p95 / p99 (ms) | First / repeat reads | Probe hit rate |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | Control | 660 / 1,169 / 3,527 | 642 / 1,956 / 2,901 | 580,518 / 830,859 | 0% |
| 2 | Expanded | 117 / 804 / 2,673 | 127 / 913 / 1,704 | 525,222 / 559,060 | 60.9% |
| 3 | Expanded | 161 / 1,117 / 3,504 | 179 / 1,698 / 2,856 | 662,336 / 842,880 | 43.1% |
| 4 | Control | 635 / 1,292 / 3,690 | 634 / 2,210 / 3,918 | 683,687 / 941,455 | 0% |

The 3,264 timed requests and 96 profile probes passed scope, projection
and ordering checks. All four runs used about 1,733 MiB of LSM cache
after profiling. Anonymous memory after the repeat was 2,839, 2,678,
2,781 and 2,832 MiB in run order. The second treatment had a higher
median and p95 than the first, and both controls were slower than the
earlier controls. The two repeat controls incurred 702,161 and 812,571
major faults. The two repeat treatments incurred 444,950 and 718,956.
These counters cover the server, including any background work. They
cannot attribute misses to a file or establish the cause of the variation.

Use `paired_latency(out, queries, candidate="expanded")` with the original
ordered 408 variants. The same question bootstrap as above gave a first-pass
p95 change of −22.9% (95% interval −43.4% to −1.8%) and a repeat change of
−40.1% (−51.2% to −29.2%). For the earlier range and window comparisons,
omit `candidate` and pass `windows=False` and `windows=True` respectively.
The resampling describes these runs and does not control for cache drift.

The post-pass probes use the same 24 frozen query positions in the short
and full schedules. In both expanded runs all 9,281,999 lookups used aligned
windows, yet only 5,654,039 and 4,001,970 hit. The threshold explains why
the earlier layout was bypassed. It does not explain the remaining misses
once alignment is active. The best first-pass p95 of 804 ms exceeded the
795 ms PostgreSQL reference. PostgreSQL's value came from the scored
post-cutover sequence, whereas these runs reopened an existing Antfly
database. They cannot establish the latency of the first search pass after
ingestion in the same process.

## Partial mappings and placement

We also tested the lower threshold with the original 32 MiB budget and
the default LSM limit. Each setting ran once over the full 408 requests
and their repeat. Use `identity_arms=list(OVERLAP_ARMS)` and `limit=408`.

| Setting | First p50 / p95 / p99 (ms) | Repeat p50 / p95 / p99 (ms) | First / repeat device reads | Probe hit rate |
| --- | ---: | ---: | ---: | ---: |
| Partial fills | 153 / 672 / 815 | 97 / 486 / 661 | 379,101 / 152,349 | 100% |
| Two placements | 200 / 705 / 911 | 204 / 1,917 / 2,371 | 422,114 / 1,129,822 | 60.5% |
| Both | 199 / 839 / 2,278 | 145 / 622 / 740 | 540,095 / 148,976 | 96.5% |

The partial-fill setting gave the lowest first-pass p95 in this
three-run series. Neither run with partial fills reported a
partially reused mapping in the 24 post-pass probes. A focused reader test
exercises that path with overlapping selections. These probes leave its
contribution to timed searches unresolved.
The two-placement setting by itself recorded 1,017,650 major faults
on the repeat pass. This sample gives no consistent reason to prefer it.

## LSM and posting budgets

The longer schedule filled the LSM cache. We kept expanded windows with
a 64 MiB mapping allowance, one placement and partial fills off. We reduced
the automatically sized LSM hard limit by 128 MiB. Its measured soft limit
and post-profile occupancy both fell by 112 MiB. With the lower limit, we
also raised the process-wide hot posting allowance from 256 to 320 MiB.
This is a separate cap. The receipts include anonymous memory for the whole
server and do not isolate the bytes of hot posting copies.

Call `compare` with `limit=408` and the names in `list(MEMORY_ARMS)`. After
the separate overlap tests, run `list(MEMORY_REVERSE)` and
`list(POSTING_REVERSE)` in separate directories. The first three rows
give the forward comparisons. Rows 4–5 and 6–7 give their respective
reverse comparisons. Row 2 is shared by both forward pairs.

| Run | LSM used / posting cap (MiB) | First / repeat p95 (ms) | First / repeat reads | Probe hit rate | Repeat end anonymous / file (MiB) |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1,733 / 256 | 1,095 / 2,095 | 636,145 / 988,603 | 36.45% | 2,848 / 300 |
| 2 | 1,621 / 256 | 766 / 1,408 | 537,790 / 781,550 | 43.1% | 2,786 / 340 |
| 3 | 1,621 / 320 | 698 / 157 | 471,574 / 74,510 | 100% | 3,243 / 2,257 |
| 4 | 1,621 / 256 | 725 / 646 | 312,549 / 83,485 | 100% | 2,748 / 4,458 |
| 5 | 1,733 / 256 | 715 / 247 | 448,991 / 181,050 | 100% | 3,053 / 2,813 |
| 6 | 1,621 / 320 | 598 / 153 | 246,055 / 59,618 | 79.4% | 2,849 / 3,529 |
| 7 | 1,621 / 256 | 724 / 666 | 318,328 / 148,122 | 100% | 2,706 / 4,223 |

The last column uses the container's anonymous and file memory counters.
File memory changed substantially between runs. It is not a measure of
which posting pages a query could access without a fault.

For each pair use `paired_latency(out, queries, memory_reverse=...)` or
`paired_latency(out, queries, posting_reverse=...)`, passing the forward
directory and the corresponding reverse directory. The two treatments
were selected for reverse runs after inspecting the forward measurements.
The intervals are exploratory and conditional on the observed runs.

| Change | First p95 change (95% interval) | Repeat p95 change (95% interval) |
| --- | ---: | ---: |
| Reduce LSM allowance with 256 MiB of postings | −15.7% (−41.6% to +15.2%) | +32.6% (−49.9% to +76.6%) |
| Raise posting allowance with the reduced LSM limit | −13.3% (−46.8% to +20.9%) | −84.0% (−88.4% to −51.9%) |

The LSM reduction alone changed direction with run order. The higher
posting allowance reduced repeat device reads and repeat p95 in both
orders. First-pass p95 was also lower in both orders, with an interval
that includes zero. The repeat maxima with 320 MiB of postings were
625 and 1,577 ms. The two runs ended with 457 and 143 MiB more anonymous
memory than their respective 256 MiB comparisons. The 64 MiB increase
in the configured cap alone cannot account for those differences.

Across the eleven short runs and fourteen full runs, all 13,536 timed
responses and 600 additional profile responses passed eligibility and
ordered page checks. The full reference has 26.16% citation recall@20
and zero ineligible pages. The driver checks ordered candidate IDs and
page projections against the first response to each query within each
series. Across series it checks against the common ordered top 20 page
reference. All runs used one binary at `7089cf3e6b`, before the subsequent
base-branch merges. These experiments do not measure fresh ingestion,
concurrent replacement, or the latency of the final review branches.

The strongest candidate for an ingestion test enables
`ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS=1`,
`ANTFLY_EXPERIMENT_ORDINAL_EXPAND=1`,
`ANTFLY_EXPERIMENT_ORDINAL_MIB=64`,
`ANTFLY_EXPERIMENT_LSM_RELEASE_MIB=128` and
`ANTFLY_EXPERIMENT_HOT_POSTING_MIB=320`. It leaves partial fills and
alternative placement off. The 598–698 ms first-pass results are
numerically below PostgreSQL's 795 ms. A matched post-ingestion run
is needed to support a performance comparison in the paper.

## Fresh ingestion with expanded ordinal windows and a larger posting budget

The test below recreates the selected `expanded64-posting` treatment on a
fresh volume. Use the stripped Linux arm64 ReleaseFast binary from Antfly
`d09f9b7d9bdb379d9d91c587c2a6a07cea9cab16` (v0.3.x). Build from Antfly's
`zig` directory with
`zig build antfly -Dtarget=aarch64-linux-musl -Doptimize=ReleaseFast -Dstrip=true -j2`.
Use a local Antfly image with that binary as the entry point and set
`IMAGE_ID` to its full Docker image ID (`sha256:` plus 64 hex digits).
Run the following from `evaluations/archive` on the prepared host. Keep
all output directories private. `CONTROL` is the full trial directory
from `9db5685bb0`, including the first-pass timing series.

```sh
python3 matched_passage_vm.py --engine antfly --antfly-image "$IMAGE_ID" \
  --antfly-dense-candidate --corpus "$CORPUS" --workload "$WORKLOAD" \
  --out "$OUT" --postcutover-effort --memory-timeline --read-iops 6000
python3 matched_passage_report.py "$OUT" --resident "$OUT/1-antfly/resident.jsonl" \
  --compare-dense "$CONTROL" --queries "$CORPUS/queries.json"
```

The public runner checks the running image and requested settings. The
five settings above supplement the control's subtree replay, HBC write
profiling and memory attribution every 128 batches. The same VM, direct
volume layout, four-bit shared index configuration, API-key readers,
precomputed vectors and 2 Hz schedule apply. Default search effort is
0.50. The scored sequence runs lexical, dense and hybrid in order before
restart. Each pass has 408 variants. The three default dense repeats and
the effort sweep run after restart. Only the first dense pass is comparable
to the PostgreSQL post-cutover reference.

The paired comparison resamples the 90 questions 5,000 times with seed
20261222. Each draw retains every variant of each selected question, then
recomputes mean recall@20 and the nearest-rank p95 on the resulting sample.
Intervals describe variation across questions within these two builds.
They do not quantify run-to-run variation, which includes independent
index construction and page-cache state.

### Measured outcome

The initial 290,936-row index was ready in 218.69 s. The last replacement
batch was acknowledged at 4,594.58 s. Both replacement indexes reached
3,901,463 rows in the same process at 4,607.98 s (847 rows/s). The
cutover probe took another 6.13 s. The 408 baseline requests and 9,216
scheduled reads during replacement all returned nonempty, eligible results
with no skips or errors.

| Operation | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Recall@20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Replacement batch write (30,481 calls) | 118 | 260 | 355 | 1,752 | — |
| Scheduled active read | 47 | 151 | 407 | 1,354 | — |
| First lexical pass | 123 | 209 | 307 | 3,288 | 13.82% |
| First dense pass | 429 | 4,454 | 5,700 | 10,788 | 25.68% |
| First hybrid pass | 1,953 | 5,742 | 6,114 | 6,271 | 28.18% |

All three scored passes had zero ineligible hits. Relative to
`9db5685bb0`, replacement reached readiness about 10% sooner. The median
dense request got faster, but dense p95 rose 134.3% (paired 95% interval
+56.0% to +159.7%). The recall change was −0.48 percentage points
(−2.21 to +1.18). Both the binary and the settings changed. This
comparison cannot isolate the effect of any one cache or scheduling policy.

Across baseline through cutover the server issued 19,678,595 reads
(147.98 GB) and 408,657 writes (124.04 GB). These totals include all
storage traffic. The sampled peak filesystem growth was 28.71 GB and the
database occupied 23.33 GB after restart. During 484 s covered by 25
first-dense-pass samples, cgroup anonymous memory fell from 5.36 to
5.19 GiB with a peak of 5.68 GiB. The counters increased by 1,487,078
major faults and 2,544,029 file refaults. That interval alone cannot
identify the allocator or which pages were displaced.

Shutdown took 0.93 s, the service was ready after 0.47 s, and both
coverage and ordered restart probes passed by 10.30 s. The three dense
repeats reproduced all 1,224 ordered page lists. Their p95s were 1,707,
1,658 and 310 ms. The last repeat is a warm observation. The first dense
pass after ingestion exceeded the matched PostgreSQL reference of 795 ms.
The earlier result on a reopened index did not generalize to cutover.

### Isolating settings under memory pressure

Use a fresh disposable database for this diagnostic. Keep the same VM,
6,000 read IOPS cap, four-bit index, binary, default search effort and
API-key tenant filters. Use the first 1,048,576 B rows in insertion
order with the 128-row batch size. After both indexes reach the exact row
count, verify the last acknowledged document, an absent key and the
foreign-tenant negative control. Save the 408 reference page lists from
this fixture with its own deployment. Keep them and all per-request data on
the private host. Results on the prefix cannot replace the full trial.

Run `retained_posting_ab.compare` with `limit=96`, `expected_rows=1048576`,
`identity_arms=PRESSURE_ORDER` and both callbacks. The public driver
uses a new process for each run on the same stopped volume. Preparation
advises away closed posting segment files and checks that fewer than 1%
of their pages remain resident. The pressure callback after the repeat
pass requests the smaller of 1.5 GiB and one third of current cgroup
memory from that container's `memory.reclaim`. It must record a decrease
in `memory.current`. This tests cache loss after reopen. It cannot show
how much memory the server releases after ingest.

The eight treatments are LSM shift plus larger posting allowance, LSM
shift, control, aligned windows, lower expansion threshold, 64 MiB of
mappings, the same plus LSM shift, then all five settings. Run them again
in reverse. Every adjacent comparison within each direction changes one
setting. Read the same 96 evenly spaced positions on each first, repeat
and post-reclaim pass. Validate the same ordered IDs and projections,
eligible scope and first 20 distinct pages. Profile 24 positions after
timing. Use `summarize_identity(out, PRESSURE_ORDER, 96)` to check the
receipts and `paired_pressure(out, queries)` with all 408 post-change
variants in original order. Compare p95 ratios for each setting using the
geometric mean of the two directions. Each of 3,000 bootstrap draws
resamples questions together with their selected variants (seed 19).
Intervals condition on the observed runs. The seven comparisons are
exploratory and share controls.

#### Measured pressure comparison on `d09f9b7d9b`

The prefix reached 1,048,576 acknowledged rows in 877.04 s and full
coverage at 878.19 s. Write p95 was 133.9 ms. All 4,608 timed responses
and 384 profiles passed the scope and ordering checks. The 96 positions
covered 77 questions. Each run began with zero resident posting pages in
the inspected files. The measured cgroup reduction was 654–767 MiB.

Each cell gives p95 in milliseconds for the forward and reverse runs.
The two p95 values are separate observations.

| Configuration | First | Repeat | After reclaim |
| --- | ---: | ---: | ---: |
| Smaller LSM and 320 MiB postings | 290 / 330 | 292 / 255 | 277 / 311 |
| Smaller LSM | 290 / 288 | 283 / 273 | 297 / 266 |
| Control | 291 / 290 | 284 / 244 | 294 / 270 |
| Aligned windows | 228 / 224 | 202 / 216 | 256 / 253 |
| Lower density threshold | 224 / 218 | 36 / 36 | 48 / 49 |
| Lower threshold and 64 MiB of mappings | 222 / 217 | 38 / 36 | 50 / 50 |
| Same plus smaller LSM | 228 / 222 | 37 / 37 | 51 / 48 |
| Same plus 320 MiB postings | 220 / 218 | 36 / 36 | 43 / 43 |

With windows enabled, lowering the density threshold from 1/8 to 1/16
reduced repeat p95 by 82.6% (paired 95% interval 81.9–82.9%) and
post-reclaim p95 by 81.0% (52.5–83.2%). Both lower-threshold profiles
served all 2,614,748 requested mappings from cache, up from 1,869,056.
The snapshot was already warm at profile time. Post-reclaim maximum
latencies still exceeded a second in both runs.

Doubling the mapping allowance to 64 MiB gave a post-reclaim change of
+3.0% (−32.2% to +57.9%). After that change, reducing the LSM limit
gave −0.7% (−33.8% to +41.2%). The LSM cache held 555 MiB at the end
of every post-reclaim pass, below the 1,621 and 1,733 MiB soft limits.
The experiment cannot establish a benefit from the lower LSM ceiling
when the cache fills.

With all four other changes held fixed, increasing the posting allowance
from 256 to 320 MiB reduced post-reclaim p95 by 12.9% (1.0–55.5%).
Device reads fell from 12,850 / 12,717 to 10,308 / 10,366 and bytes read
from 203 / 181 MB to 104 / 106 MB. With the LSM shift alone, increasing
the posting allowance instead gave a paired p95 change of +4.5%
(+2.0% to +7.4%). The effect depended on the other settings. These
prefix results do not establish a production default or a full-corpus win.

### Cold restart and I/O scheduling stress test

These measurements use a 300 read IOPS cap on the 4-vCPU, 8-GiB VM.
They are separate from the 6,000-IOPS qualification. The initial attempt
to load A at 300 IOPS received HTTP 429 after the 196,608-row progress
sample. For the cold-read diagnostic, prepare all 290,936 A rows at
6,000 IOPS, verify both indexes, then stop the database. Preserve the
`expanded64-posting` settings on `d09f9b7d9b` and vary only
`ANTFLY_EXPERIMENT_STORAGE_IO` across clones of a single stopped seed.

For each isolated copy, sync and request eviction from the guest page
cache for all files in that volume. Check residency with `mincore`
before starting. All four trials observed zero resident pages on those
files. Check the 300-IOPS device cap, time the first correct acknowledged
document from start and check the foreign-tenant and missing-key controls.
Issue the first eight post-change filters with A embeddings at two
arrivals/s. Compare all 100 ordered IDs, tenant scope and pages per query
with the saved seed responses. Read counters cover the entire container.

| Scheduler | First document (s) | Cold wave (s) | Reads | MB read |
| --- | ---: | ---: | ---: | ---: |
| Off | 1.043 | 34.805 | 10,470 | 632 |
| On | 1.038 | 34.594 | 10,410 | 630 |
| On | 1.040 | 34.787 | 10,470 | 631 |
| Off | 1.040 | 33.890 | 10,200 | 629 |

All 32 responses matched. The scheduler did not produce a repeatable
reduction. At wave end the server reported no running or completed LSM
compactions. At the next sample 20 s later each trial had one running
compaction with 294 MB of input. That observation does not establish
the source of the reads during the wave.

In another fresh run, six idle intervals following the document probes
accounted for 27,409 reads over 92.0 s, before the first dense request.
The following eight-query wave took 15.94 s. The idle interval changes
both background progress and cache residency. It does not isolate their
individual effects.

The same run then acknowledged 16,384 B rows with a 94 ms batch p95.
All 22 scheduled A reads succeeded with a 515 ms p95 and no skips. The
B applied and target sequences were both 128 before shutdown. The next
cold wave after restart took 37.86 s. The first sequence sample was
0/0 and the last 128/128. No sample established a positive backlog
during the wave, so this is not evidence of search performance during
active replay.

#### Separating startup work from demand reads

We repeated the off configuration on a second frozen seed. Two copies
received the eight queries immediately. Two others waited 35 s after
the document probes, with no search traffic during that interval.
We sampled guest page residency by file family with `mincore` after
each interval. The trial persisted only aggregate byte counts.

| Timing | Eight-query wave (s) | Server reads during wave | Vector files resident before first search (MB) |
| --- | ---: | ---: | ---: |
| Immediate | 32.57 / 32.45 | 9,800 / 9,725 | Unmeasured |
| After 35 s idle | 13.83 / 13.51 | 4,170 / 4,110 | 300 / 300 |

Each idle interval incurred another 10,560 reads before search, so
waiting increased total time to results. Immediately dispatched searches
left 307 MB of vector files and 124–125 MB of postings resident at wave
end. The idle intervals alone left about 5 MB of postings resident.
Residency cannot identify which caller loaded a page or count device reads.

On a third seed we generated the optional compact vector directory during
load with `ANTFLY_EXPERIMENT_VECTOR_METADATA=1`, kept payload sharing
off and compared opening that seed with the directory disabled, enabled,
enabled and disabled. The two enabled cases brought 28.3 MB of directory
pages into memory. All four left 289.5 MB of vector files resident.
Disabled waves took 34.20 / 33.98 s (10,284 / 10,213 reads). Enabled
waves took 34.09 / 34.30 s (10,238 / 10,300 reads). Neither opening
mode changed the ordered results or established a latency advantage.

### Cache occupancy while writes stop and searches continue

A diagnostic on Antfly v0.3.x branch revision `65d3f9cb29` used the four-vCPU,
8 GiB VM with a 3 GiB container limit, swap disabled for the container
and 6,000 read IOPS. It used a 256 MiB posting allowance, a 128 MiB LSM
budget shift and replay subtrees. Four fresh copies of the same 786,432-row
prefix served the 408 frozen dense requests once before writes. Each trial
then ingested 65,536 rows into a separate table while issuing two scheduled
reads per second against the first table. After acknowledgement we ran
serial reads continuously for at least 70 seconds, checked both tables,
paused for eight seconds and ran the first 96 searches again.

| Run | Indexed (s) | Reads during writes | Continuous reads | Continuous p95 (ms) | Cache before / after idle (MiB) | Anonymous memory before / after idle (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 50.02 | 100 | 561 | 212 | 560 / 503 | 1,688 / 1,701 |
| 2 | 48.65 | 97 | 572 | 201 | 560 / 508 | 1,666 / 1,624 |
| 3 | 50.41 | 94 | 561 | 206 | 560 / 516 | 1,672 / 1,785 |
| 4 | 50.01 | 100 | 520 | 213 | 560 / 511 | 1,677 / 1,664 |

Indexed time runs from dispatch through the first observed full text
and vector counts. All 391 scheduled reads completed. All 4,621 dense
responses across the four phases matched the seed's ordered results.
Document and cross-tenant checks passed. Cache charges fell during
every idle window, while cgroup anonymous memory increased in two.
These counters measure different things.

Runs 2 and 3 requested `ANTFLY_EXPERIMENT_POST_INGEST_READ_TRIM=1`.
Review of that revision showed the maintenance tick operated on the
control-layer resource manager while the linked storage owner held the
blocks. The linked metrics interface also omitted the trimmed byte
counter and aggregate data-block occupancy. Treat all four as observations
of the original path. They cannot establish a causal effect of the flag.

### Continuous-read reclamation in the linked storage owner

We repeated the four trials on [v0.3.x revision `02c922948e`](https://github.com/antflydb/antfly/commit/02c922948e4a9ff69be7f6285fa036f917a6894c).
This version sends the maintenance request to the owner of the LSM
block cache and exports the owner's counters. We verified the stripped
Linux ARM64 ReleaseFast executable inside the image against its build
SHA-256 digest, `025cb8291fb350f4310ad6e10d3940ae3addea77c68e0ce8934327cd77dd0c1e`.
An initial packaging attempt prevented the worker from starting and
ended before ingest. The measured image restored executable permissions
to 0755 with the same binary contents.

All four runs used this single binary and fresh copies of one new
786,432-row seed. The VM, memory limits, 65,536-row second table,
timing and checks were the same as above. Only
`ANTFLY_EXPERIMENT_POST_INGEST_READ_TRIM` varied between runs.
Indexed time includes the wait for both indexes after the last write.

| Run | Trim | Last write (s) | Indexed (s) | Write p95 (ms) | Scheduled reads completed / due | Scheduled p95 (ms) | Continuous reads | Continuous p95 / p99 (ms) | Last 96 p95 (ms) | After idle p95 (ms) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Off | 50.01 | 53.56 | 179 | 100 / 100 | 1,089 | 659 | 193 / 287 | 161.37 | 198 |
| 2 | On | 47.77 | 48.01 | 109 | 96 / 96 | 841 | 671 | 194 / 292 | 160.72 | 170 |
| 3 | On | 47.72 | 48.01 | 107 | 96 / 96 | 717 | 701 | 165 / 187 | 164.91 | 169 |
| 4 | Off | 48.53 | 48.64 | 111 | 97 / 97 | 812 | 617 | 200 / 296 | 161.85 | 162 |

All 389 scheduled reads completed without skips. The ordered result
checks passed on 5,053 dense responses across warmup, writes, continuous
reads and resumed reads. The first and last 96 measurements are subsets
of the continuous reads. Document and cross-tenant checks passed.

The following memory measurements are in MiB. The trim counter measures
cache charges released by continuous-read reclamation. The minimum cache
value is the lowest sample during continuous reads. End and idle samples
bracket the eight-second pause. Read operations cover the continuous
interval, whose query count varies by run.

| Run | Trim released | Minimum cache | End cache | End data blocks | End resource charge | End anonymous | Idle cache | Idle anonymous | Read operations |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0 | 559.97 | 560.00 | 416.19 | 755.49 | 1,745.11 | 543.29 | 1,799.95 | 105,212 |
| 2 | 69.99 | 494.88 | 559.99 | 416.19 | 741.15 | 1,697.11 | 548.46 | 1,720.54 | 124,621 |
| 3 | 69.99 | 503.52 | 560.00 | 416.22 | 737.47 | 1,691.93 | 548.52 | 1,692.75 | 58,939 |
| 4 | 0 | 559.97 | 559.99 | 416.21 | 734.64 | 1,707.41 | 525.98 | 1,720.47 | 191,033 |

Both enabled runs released one eighth of the 560 MiB soft limit while
queries continued. The first samples above 559 MiB after the observed
minima came 11 and 3 seconds later. The final 96 p95 values ranged from
160.72 to 164.91 ms across all four runs. Anonymous memory increased
during all four idle intervals even as cache charges dropped. Cgroup
anonymous memory and resource charges overlap and have different
coverage. Their difference does not measure leaked bytes.

These results verify that the scheduler reaches the cache owner. With
two runs per setting and substantial variation in I/O, they do not
establish a sustained latency or memory benefit. This experiment uses
a prefix and a separate write table. It does not qualify the full
post-ingestion workload or establish a new production default.

## Serving WAL ownership on a fresh full build

This diagnostic asks how much memory the serving write-ahead log (WAL)
still owns after indexing, and how that amount changes across restart.
Use the same frozen inputs, shared four-bit index, 128-row batches, API
keys, 2 Hz schedule and search effort as the expanded-window run above.
The comparison uses Antfly v0.3.x at
`4ede761f6aeb0172a283ec54c57cdc21e6df7640`. The host ran
other compiler jobs during part of the experiment. The four-vCPU, 8 GiB
guest ran only this database, on a fresh writable volume at 6,000 read
IOPS. The run adds a loopback health endpoint and memory sampling. Treat
differences across these two builds as descriptive.

Use the stripped Linux arm64 ReleaseFast binary built with
`zig build -j2 antfly -Dtarget=aarch64-linux-musl -Doptimize=fast -Dstrip=true -Dantfly-version=0.3.12-walmem.4ede761f6a`.
The executable SHA-256 was
`2c168f2af593631919595845b1d032b914a42589db757af0a44b5537fb1b2b7f`.
Replace the executable in the previous image and verify its hash and
execute permission inside the new image. Use the full local Docker image
ID for `IMAGE_ID` and the earlier `d09f9b7d9b` receipt directory for
`CONTROL`. From `evaluations/archive`, run

```sh
python3 matched_passage_vm.py --engine antfly --antfly-image "$IMAGE_ID" \
  --antfly-dense-candidate --corpus "$CORPUS" --workload "$WORKLOAD" \
  --out "$OUT" --memory-timeline --serving-memory --read-iops 6000
python3 matched_passage_report.py "$OUT" --resident "$OUT/1-antfly/resident.jsonl" \
  --compare-dense "$CONTROL" --queries "$CORPUS/queries.json"
```

The runner samples process RSS and selected server gauges between
passes and about once per minute during replacement. It records cgroup
memory every 20 seconds separately. The server refreshes its cached
metrics on a five-second interval. Scrapes can lag process readings.
A 256-row synthetic check completed its writes before the first refresh.
A 4,096-row check observed 998,064 WAL bytes after the refresh and
797,056 after recovery. Both checks verified ordered dense results under
a tenant filter across restart.

Serving WAL bytes include individual nodes, transaction chunks, reserved
pool pages and replay buffers. Live pooled nodes are already included in
reserved pages. Source payloads have a separate charge. This run left
experimental WAL pooling and read-time trimming off. The measurements
cannot isolate either mechanism's effect. Cache charges, resource
reservations and process RSS overlap. Subtracting them cannot establish
the size of an allocation leak.

### Results with serving WAL counters

The initial index reached 290,936 rows in 252.51 s. The last replacement
write finished at 5,108.79 s. Both replacement indexes reached 3,901,463
rows in the same process at 5,125.19 s (761 rows/s), 16.40 s later.
The cutover probe took 3.17 s. All 408 baseline and 10,251 replacement
reads completed without skips, errors, empty responses or ineligible hits.
All three scored passes also had zero ineligible hits.

| Operation | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) | Recall@20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Replacement batch write (30,481 calls) | 138 | 290 | 395 | 4,430 | — |
| Scheduled active read | 45 | 153 | 342 | 3,339 | — |
| First lexical pass | 123 | 212 | 794 | 1,659 | 13.82% |
| First dense pass | 602 | 2,311 | 3,694 | 9,567 | 26.87% |
| First hybrid pass | 404 | 2,394 | 3,813 | 8,570 | 28.76% |

Against the earlier expanded-window run, first dense p95 fell 48.1%
(paired 95% interval −56.9% to −18.7%). Median latency rose from 429
to 602 ms and convergence took 11.2% longer. Recall@20 changed by +1.19
percentage points (−0.64 to +3.11). The paired intervals cover variation
among questions within this pair of runs. The first dense p95 remained
above the matched PostgreSQL reference of 795 ms.

Baseline through cutover included 21,337,923 device reads (158.05 GB)
and 429,466 writes (130.17 GB). Sampled peak filesystem growth was
26.71 GB. Storage after restart was 25.10 GB. During the 363 s covered
by 19 first-dense-pass samples, the cgroup recorded 1,270,193 major faults
and 2,639,629 file refaults. Cgroup file memory fell from 2.04 to
1.41 GiB. These counters cover all files.

The 85 replacement memory samples had no missed scrapes. The following
phase readings are in MiB. The before-replacement sample precedes the
scheduled baseline. The pre-restart reading follows an additional replay
of the original query cohort.

| Phase | Anonymous RSS | Resource charges | LSM cache | Serving WAL | Source payload charge | HBC node metadata charge |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Before replacement | 1,405.12 | 391.62 | 241.67 | 90.07 | 67.50 | 76.53 |
| Cutover | 5,247.05 | 1,842.73 | 1,109.92 | 141.74 | 197.50 | 332.12 |
| After lexical | 4,884.55 | 1,750.74 | 1,345.58 | 141.74 | 119.43 | 271.95 |
| After dense | 5,846.38 | 2,268.56 | 1,620.99 | 141.74 | 237.50 | 329.00 |
| After hybrid | 6,440.50 | 2,273.99 | 1,620.99 | 141.74 | 237.50 | 329.02 |
| Before restart | 6,500.00 | 2,200.53 | 1,620.99 | 141.74 | 237.50 | 330.24 |
| Recovered | 1,274.75 | 502.86 | 345.14 | 124.22 | 157.49 | 0.00 |
| Repeat 1 | 2,934.53 | 2,071.91 | 1,621.01 | 124.22 | 121.28 | 325.60 |
| Repeat 2 | 2,972.50 | 2,158.31 | 1,621.01 | 124.22 | 121.28 | 330.17 |
| Repeat 3 | 3,078.58 | 2,160.69 | 1,620.98 | 124.22 | 121.28 | 330.17 |

Shutdown took 1.13 s. The service answered after 0.38 s and both
coverage and ordered probes passed by 14.17 s. The three recovered
dense p95s were 943, 212 and 160 ms. All 1,224 ordered page lists
matched their first-pass counterparts.

At nearly equal LSM occupancy before restart and after repeat 3,
anonymous RSS differed by 3,421 MiB. Serving WAL allocation differed
by 17.52 MiB. Its pre-restart total included 62.90 MiB in nodes and
78.85 MiB in transaction chunks. The recovered log used replay buffers.
During hybrid search alone RSS grew 594 MiB while measured resource
charges rose 5 MiB. This rules out growth in live serving WAL bytes as
the main explanation. It leaves allocator retention and allocations
outside the counters unresolved. No matching sampled posting or HBC
batch log entries were available, so their sizes remain unknown.

### Fixed-index memory attribution protocol

The following controls require an instrumented kernel. The trial above
predates them. Add `--fixed-memory-passes 3` to the matched serving-memory
command. After scoring and before restart, the driver records a baseline
and runs three cycles of the same 408 dense queries followed by the same
408 hybrid queries without writes. Every query uses the original eligibility
set and must return its original ordered pages. Any mismatch fails the run.
The report exports only the fixed phase names and aggregate byte counters.
The additional requests affect cache warmth at restart. Compare recovery
only across runs using the same number of passes.

Run the unchanged configuration first. Vary one switch per subsequent run.

| Switch | Diagnostic |
| --- | --- |
| `--owner-allocations` | Compare requested live bytes with sampled resident pages that have no live overlap in the linked storage owner. |
| `--ordinal-map-mib 0` | Verify the authoritative lookup path when neither ordinal map grows. |
| `--rss-trim` | Check whether anonymous memory pressure leads to bounded cold-cache release. |

Use the independent uninstrumented trial for latency. The allocation probe
adds bookkeeping. Historical addresses can be reused by other allocators,
and its sparse page coverage cannot establish a leak. Compare changes at
matching phase boundaries. Process memory, manager charges, idle HBC
workspaces, hot posting reservations and the two map capacities overlap.

### Separate attribution and timing runs

The linked allocation probe adds work on allocation and free. Use a fresh
database for each invocation. In the diagnostic run, perform two additional
dense and hybrid passes before restart. Compare ordered page lists and check
eligibility on every request. Capture process and cgroup residency, owner
counters, pass latency and physical reads. The extra requests change the
cache state before restart.

```sh
python3 matched_passage_vm.py --engine antfly --antfly-image "$IMAGE_ID" \
  --antfly-dense-candidate --corpus "$CORPUS" --workload "$WORKLOAD" \
  --out "$ATTRIBUTION" --read-iops 6000 --memory-timeline --serving-memory \
  --owner-allocations --fixed-memory-passes 2 --retained-memory-screen
python3 matched_passage_vm.py --engine antfly --antfly-image "$IMAGE_ID" \
  --antfly-dense-candidate --corpus "$CORPUS" --workload "$WORKLOAD" \
  --out "$TIMING" --read-iops 6000 --candidate-timing
```

The optional reader screen keeps the stopped trial. On a separate writable
copy it compares the candidate with mapping limits of 32, 64, 128 and zero
MiB, then RSS trimming, then the original candidate again. Each process gets
the same readiness query and two serial passes over 96 evenly spaced variants.
The copy is reused in order. Request cache eviction for regular files on that
copy before each process. The kernel can retain pages. Check exact ordered
candidates against the first run and the top 20 pages against the original
trial. These recovered reads cannot establish a post-ingestion benefit.
Check bypasses and bytes reclaimed before interpreting a change. An inactive
policy gives no evidence of improvement. The screen requires the local
`python:3.12-alpine` helper image and space for the copy plus 12 GiB free
on both host and guest. Keep credentials and raw results on the trial host.

Candidate timing keeps the expanded ordinal windows and posting allocation
settings. It removes the benchmark profiling switches, owner probe, extra
pre-restart passes and health polling. It still checks recovery and three
default-effort repeats. Optional `--ordinal-map-mib` and `--rss-trim` overrides
are recorded with the applied settings. Keep 300-IOPS stress receipts separate
from the 6,000-IOPS paper comparison. Paired comparisons require the same cap.

Run `python3 matched_passage_report.py "$ATTRIBUTION" --resident "$ATTRIBUTION/1-antfly/resident.jsonl"`
after the screen finishes. The trial's `reader_screen` array keeps both
controls in execution order. It checks configured map budgets and
recomputes p50, p95 and p99 from each 96-query pass. The report includes
aggregate I/O and memory counters. It omits the raw request timings.

### Fixed-memory control on 4002bd7aec

This diagnostic used the v0.3.x storage kernel at `4002bd7aec`, the
four-bit shared index and the 6,000-read-IOPS guest above. It included
allocation probes. Keep it separate from timings for a release build.

The initial index was ready in 214.86 s. The replacement covered 3,901,463
rows at 4,697.17 s, about 9.2 s after the last acknowledged write. All
408 baseline requests and 9,395 requests during replacement completed,
with zero skips, errors or ineligible results. The replacement-window
search p95 was 180.9 ms and write p95 was 286.3 ms.

| First pass after cutover | p95 (ms) | Recall@20 |
| --- | ---: | ---: |
| Lexical | 177.5 | 13.69% |
| Dense | 1,300.3 | 26.40% |
| Hybrid | 1,208.5 | 29.64% |

The two additional dense passes before restart took 950.7 and 601.9 ms
at p95. The paired hybrid passes took 868.1 and 802.3 ms. The three dense
passes after restart took 594.6, 508.4 and 238.4 ms. Each repeat returned
the same ordered pages as its initial pass. Warmup alone can materially
affect the result. The first pass missed the PostgreSQL comparator of
795 ms.

| Boundary | Anonymous RSS (MiB) | Live requested (MiB) | Resource charges (MiB) | LSM cache (MiB) |
| --- | ---: | ---: | ---: | ---: |
| Cutover | 4,864 | 6,265 | 1,815 | 1,066 |
| Lexical | 4,783 | 5,910 | 1,672 | 1,294 |
| Dense | 5,163 | 6,397 | 2,218 | 1,621 |
| Hybrid | 5,107 | 6,298 | 2,113 | 1,621 |
| Before restart | 5,222 | 6,412 | 2,141 | 1,621 |
| After recovery | 1,227 | 558 | 468 | 345 |
| After repeat three | 2,920 | 1,899 | 1,922 | 1,621 |

These measurements overlap. Allocators can reserve untouched virtual
capacity, and anonymous RSS can include freed memory. The approximately
594 MiB hybrid increase observed on a prior revision did not recur.
The seven-arm retained screen reproduced ordered results. Neither map
grew and RSS trimming released no bytes during that screen. Differences
between its first and last control make it unsuitable for choosing a map
budget or enabling trimming.

### Testing lifetime policies

Use fresh volumes with the same input boundary. Add one of
`--construction-scratch`, `--checkpoint-scratch`, or `--query-scratch`
to the attribution command, omitting `--retained-memory-screen`.
Use `--phase-scratch` for all three. Evaluate `--file-pressure`
independently, then combine it with a supported scratch policy. These
switches can also be used in otherwise uninstrumented candidate timing.
Keep any older retained screen on its original settings.

The memory receipts keep byte gauges separate from the `activity` object,
which contains admissions, denials, overflows, generation counts and
cgroup pressure signals. Missing measurements on older builds remain
absent. A zero count of admissions cannot support an estimate of the
benefit of that domain. Check actual trim bytes for the file-pressure
experiment. Compare the first dense pass, throughput through readiness,
ordered results, recall, isolation and recovery before consulting warm
repeat measurements.

For the matched uninstrumented treatment use the same VM and corpus on
both runs. Use `--antfly-dense-candidate --candidate-timing` for the
control and add the selected lifetime switches for the treatment.
Keep the receipts, frozen queries and ordered results on the private host.

```sh
python3 matched_passage_report.py "$TREATMENT" \
    --compare-memory-timing "$CONTROL" --queries "$CORPUS/queries.json"
```

The paired comparison checks ordered pages across independent builds,
in addition to the repeat checks on each build. A discrepancy warrants
examining index construction and repeatability before attributing it to
memory policy. Report both acknowledgement and searchable throughput.
The first dense p95 is measured after the lexical pass, before any warm
repeats or restart. The paired intervals resample questions within this
schedule. They do not estimate variation across independent ingestions.

### Timing with scratch and file pressure

Both timings used the same 6,000-read-IOPS setup and candidate settings.
The second enabled `--phase-scratch --file-pressure`. Neither used the
owner probe. These are separate index builds with different revisions,
so the comparison tests the package of changes. It cannot identify which
individual policy affected performance.

| Metric | Control `4002bd7aec` | Scratch and pressure `519c1c59bf` |
| --- | ---: | ---: |
| Replacement acknowledgement (s) | 3,960.87 | 4,238.66 |
| Searchable convergence (s) | 3,977.12 | 4,243.92 |
| Throughput through convergence (rows/s) | 981.0 | 919.3 |
| Write p95 (ms) | 197.3 | 213.9 |
| Scheduled replacement-window reads | 7,955 | 8,488 |
| Active-index p95 (ms) | 179.9 | 178.2 |
| First dense p95 after cutover (ms) | 1,301.1 | 1,535.2 |
| Dense recall@20 | 26.1% | 24.6% |
| Hybrid p95 (ms) | 1,029.7 | 675.0 |

Both runs converged while serving, with zero skips, errors and ineligible
results. The treatment read 127.27 GB and wrote 126.10 GB from baseline
through cutover. Its first dense p50, p99 and maximum were 710.5, 1,993.3
and 7,053.0 ms. The change in dense p95 was +18.0% (paired 95% interval
+3.4% to +33.0%). The recall change was −1.52 percentage points (−4.24 to
+0.96). Only 18 of 408 ordered page lists matched across builds. After
restart, each repeat matched all 408 first-pass lists from the same build.
Treatment repeat p95 fell to 590.8, 604.2 and 170.7 ms.

The treatment missed the first-pass latency and recall targets. Throughput
through convergence fell 6.3%, outside the 5% allowance. One pair of runs
cannot establish variation across ingestions. Leave the combination
experimental. Use `--io-pressure` and `--transient-admission` with the
diagnostic run to check whether one-pass reads bypass the cache. Inspect
pressure, bypass and reuse counts before attributing a change to admission.
Keep `--flex-replay` separate because a smaller replay window can affect
tree construction.

### Checking allocation attribution

Inspect `allocation_coverage` at each serving boundary and at the
replacement peak before interpreting `requested_allocation_changes`.
The named fraction covers requests above 32 KiB attributed to an explicit
operation. `other_scope_bytes` means the probe recorded an address without
a named scope. `unclassified_bytes` means the probe could not track an
address. An independent counter sample can also disagree with the sum,
in which case the report leaves the fraction null. Neither category
establishes a leak. Verify that every exported buffer leaves the tracking
allocator's ownership when control crosses the storage ABI.

### Diagnose the first dense pass

Add `--first-dense-profile` to a matched `--serving-memory` diagnostic.
The driver requests profiles on the 408 scheduled replacement dense
queries after the lexical pass. It makes no extra requests, keeps the
original eligibility and ranking checks, and saves selected numeric
counters locally. It discards debug hits. Keep the per-request file
and inputs on the private host.

The aggregate report groups the first and last 102 requests separately
and shows the same 21 requests at or above the nearest-rank p95 position
by wall time. Each stage reports its own sample count. Missing counters
are unknown. Parent and child timings overlap, so do not add them.
Compare ordinal cache coverage, posting scoring, exact reads and
projection time within the slow group. Profiling changes the request and
response cost. Use a separate `--candidate-timing` run for release gates.

### Combined pressure diagnostic on `70457408d3`

This was a full 6,000-read-IOPS diagnostic with construction, checkpoint and
query scratch, file and I/O pressure, transient admission and the allocation
probe. There was no flexible replay or first-pass profiling. Compare it with
the instrumented control on `4002bd7aec`, which reached 830.6 rows/s.
Instrumentation changes allocation and timing, so a separate timing control
is required for release decisions.

All 3,901,463 replacement passages were acknowledged in 5,121.15 s. The
index reached coverage in 5,128.63 s or 760.7 rows/s, 8.4% below the
instrumented control. Write p95 was 303.4 ms. All 408 baseline and 10,258
migration arrivals completed with eligible, nonempty results. Active search
p95 was 151.8 ms. Baseline through cutover used 21,371,777 device reads
(158.40 GB) and 452,268 writes (132.00 GB). Filesystem growth peaked at
29.17 GB and measured 24.08 GB after restart.

| First pass | p50 (ms) | p95 (ms) | p99 (ms) | Maximum (ms) | Recall@20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Lexical | 115.3 | 174.4 | 224.3 | 430.0 | 13.82% |
| Dense | 310.7 | 1,120.3 | 1,457.8 | 5,710.0 | 25.76% |
| Hybrid | 260.3 | 1,065.7 | 1,400.3 | 8,301.2 | 29.32% |

Of the 408 dense requests, 57 took at least 795 ms. The successive
quarters contributed 23, 13, 10 and 11. Anonymous RSS was 4,411 MiB at
cutover, 4,971 after dense search and 5,459 before restart. A construction
scratch request was denied once in the recorded ingestion samples.
The read-trim counter showed zero bytes released.

The last dense sample and the final pre-restart sample both reported
4,663 major faults/s and 14,480 file refaults/s. All pressure decision
counts stayed fixed, yet the first-touch bypass count rose from 178,301
to 536,300 while reuse admissions rose from 26,454 to 32,198. The two
additional pre-restart dense passes had p95 of 777.5 and 988.5 ms and
issued 227,648 and 413,001 device reads. This is evidence that admission
continued to act on an old sample. It does not isolate why sampling
stopped or establish the cause of the entire tail.

After restart the server responded at 0.55 s and both recovery probes
passed by 12.74 s. Three dense repeats reproduced 408/408 ordered page
lists each with p95 of 783.9, 129.3 and 106.4 ms. The first scored pass
missed the latency, recall and throughput targets.

The linked diagnostic on this revision could attribute exported response
buffers to the allocating context after their release by the host, and
could not read the physical storage archive's thread-local scopes. Do
not infer a leak or a subsystem breakdown from these requested-byte
totals. The corrected Linux server on `86a484f87e` passed the synthetic
two-arm ownership check with 8,192 and 16,384 rows. In the 16,384-row
text-only arm, 256 status polls without writes added 2.0 MiB to the old
live counter and less than 0.001 MiB on the corrected build. This
measures accounting accuracy, not resident memory savings.

### First dense pass with corrected allocation accounting

On Antfly v0.3.x revision `86a484f87e` we used `--antfly-dense-candidate` on the
4-vCPU, 8 GiB VM with 6,000 read IOPS and added `--io-pressure`,
`--transient-admission`, `--serving-memory`, `--memory-timeline`,
`--owner-allocations`, `--first-dense-profile` and
`--fixed-memory-passes 2`. We kept the normal four-bit construction
and public effort setting. We left the scratch experiments off.

The 3,901,463 replacement rows became searchable in 5,066.516 s
(770.0 rows/s), 21.27 s after the last acknowledgement. Write p95 was
296.8 ms. All 408 baseline and 10,134 migration arrivals completed, with
zero skipped, empty, failed or ineligible responses. Migration p95 was
168.7 ms. Use unprofiled trials to compare serving speed.

| First pass | p50 (ms) | p95 (ms) | Recall@20 |
| --- | ---: | ---: | ---: |
| Lexical | 113 | 169 | 13.817% |
| Dense with profiling | 712 | 2,697 | 26.0465% |
| Hybrid | 262 | 870 | 29.4087% |

Two more dense passes before restart took 795.7 and 707.9 ms at p95,
with 435,514 and 411,638 device reads. After restart the three passes
took 698.2, 153.4 and 140.4 ms. All three reproduced all 408 ordered
page lists.

| Boundary | Anonymous RSS (MiB) | Tracked live bytes (MiB) | Live posting blobs (MiB) | LSM cache (MiB) |
| --- | ---: | ---: | ---: | ---: |
| Cutover | 4,683 | 2,142 | 251 | 830 |
| After lexical | 4,843 | 1,946 | 0 | 1,057 |
| After dense | 5,417 | 2,532 | 0 | 1,621 |
| Before restart | 5,839 | 2,543 | 0 | 1,621 |
| Recovered | 1,344 | 830 | 0 | 494 |
| First recovered repeat | 2,874 | 1,955 | 0 | 1,621 |

The corrected probe and process RSS measure different populations.
Subtracting them cannot establish allocator retention. There were 84
ingestion samples and no failed scrapes. The pressure decision counts
stopped advancing during search, even though LSM cache occupancy rose.
This motivates independent sampling with expiry.

The 21 slowest dense requests averaged 2,857 ms in HBC, including
402 ms in reranking and 14 ms scoring leaves. Ordinal resolution averaged
422 ms, and mapping hits covered 4.5% of the requested positions in
this cohort versus 52.5% overall. We did not collect the separate native
lookup counter during this trial. The remaining HBC time is unattributed.

For each complete stage, the report subtracts the measured duration from
each matching wall time, floors the remainder at zero and recomputes p95
over all 408 requests. This optimistic arithmetic holds all other costs
fixed. Removing ordinal resolution alone leaves 2,427 ms, and removing
reranking alone leaves 2,328 ms. Neither estimate predicts the effect of
a cache policy on subsequent requests. Preserve the unmodified first pass
as the qualification metric.

### Uninstrumented pressure policy timing

We compared `4002bd7aec` and `4decf12c5a` with `--antfly-dense-candidate`
and `--candidate-timing`. The latter added `--io-pressure` and
`--transient-admission`. Both used the shared layout, the same workload
and disk cap, and default search effort. The first scored dense pass came
after lexical queries, with no intervening restart or dense warmup.

| Metric | Candidate control | Pressure and transient admission |
| --- | ---: | ---: |
| Last acknowledgement (s) | 3,960.9 | 4,310.2 |
| Searchable convergence (s) | 3,977.1 | 4,323.1 |
| Rows/s through convergence | 981.0 | 902.5 |
| Write p95 (ms) | 197.3 | 241.0 |
| Replacement-window searches completed / scheduled | 7,955 / 7,955 | 8,647 / 8,647 |
| First dense p95 (ms) | 1,301.1 | 1,506.1 |
| Dense recall@20 | 26.11% | 27.50% |
| Three post-restart dense p95s (ms) | 896, 538, 315 | 946, 932, 1,389 |

The pressure candidate fell short of both the 795 ms target and the
ingestion requirement. Acknowledged and searchable throughput fell by
8.11% and 8.00%. The paired dense p95 change was +15.76% (95% interval
+2.43% to +33.74%). Recall changed by +1.40 percentage points
(−0.68 to +3.55). These intervals resample the 90 questions within this
pair. They cannot measure run-to-run variance. Keep the treatment experimental.

Both arms passed serving and restart checks. All three restart passes
matched each arm's own ordered pages on 408/408 queries. Only 26/408
orderings matched between independently built indexes. The two builds
differ in code as well as the enabled switches. This comparison cannot
establish identical rankings on a fixed tree or attribute the observed
change to a single switch.

The external launcher initially recorded two older scratch switches in
its expected configuration file. We kept the original receipt, checked
the command, run protocol and applied configuration against the control
plus the two pressure settings, and regenerated only the report.

### Small allocations in the linked storage owner

On the same uninstrumented timing protocol, v0.3.x revision
`77c4e4dc79` enabled `--owner-slabs` as its only added memory switch.
The allocator handles small requests inside the Linux storage context.
The server can return a slab to the OS when its last allocation is freed.
This trial kept the default search effort and four-bit cosine HBC.

| Metric | Candidate control `4002bd7aec` | Owner slabs |
| --- | ---: | ---: |
| Last acknowledgement (s) | 3,960.9 | 3,609.4 |
| Searchable convergence (s) | 3,977.1 | 3,612.6 |
| Rows/s through convergence | 981.0 | 1,080.0 |
| Write p95 (ms) | 197.3 | 193.4 |
| Active-index p95 during replacement (ms) | 179.9 | 169.1 |
| First dense p95 (ms) | 1,301.1 | 1,399.9 |
| Dense recall@20 | 26.11% | 26.30% |
| Hybrid p95 (ms) | 1,029.7 | 1,194.7 |

The treatment completed all 408 baseline and 7,226 replacement-window
reads with no errors, skips or ineligible results. From baseline through
cutover it issued 13,615,234 reads (112.27 GB) and 422,738 writes
(123.87 GB). The reported lifetime memory peak at cutover was 7.15 GB,
which includes file cache. This timing arm did not track anonymous RSS.

First dense p50, p99 and maximum were 265.9, 2,292.7 and 3,276.3 ms.
The change in dense p95 was +7.60% (paired 95% interval −15.25% to
+28.58%). The recall change was +0.20 percentage points (−1.69 to
+2.04). Only 24 of the 408 ordered page lists matched between builds.
All 408 matched within the treatment on each restart pass, with p95 of
678.4, 609.0 and 526.7 ms. The restart checks passed.

Throughput through convergence improved by 10.09% in this pair.
The first dense pass still missed the 795 ms requirement. The restart
passes cannot substitute for post-ingestion performance. Additional
profiling is needed before choosing the next intervention.

### First dense pass with owner slabs and first-touch mapping admission

The diagnostic build at `77c4e4dc79` used the 6,000 read IOPS protocol
with `--antfly-dense-candidate --owner-slabs --ordinal-first-fill`,
`--serving-memory --memory-timeline --owner-allocations` and
`--first-dense-profile --fixed-memory-passes 2`. These measurements
include instrumentation. Use the separate uninstrumented arm for
throughput decisions.

All 3,901,463 replacement rows were searchable after 4,211.0 seconds.
The 408 baseline and 8,423 replacement-window requests completed with
zero drops, errors or ineligible results. First-pass lexical, dense and
hybrid p95 were 215.9, 1,189.2 and 1,061.3 ms. Their respective recall@20
values were 13.69%, 27.01% and 30.15%. Dense p50 was 198.9 ms, p99 was
2,197.0 ms and the maximum was 4,299.3 ms.

| Point in the same process | Anonymous RSS (MiB) | Requested live storage allocations (MiB) |
| --- | ---: | ---: |
| Cutover | 3,666 | 2,517 |
| After lexical | 2,870 | 2,026 |
| After dense | 3,488 | 2,443 |
| After hybrid | 3,492 | 2,447 |
| After two more dense and hybrid passes | 3,560 | 2,509 |

Before restart, dense repeats measured 539.8 and 577.6 ms p95. After
restart all three passes reproduced all 408 ordered page lists, with
700.3, 703.0 and 748.5 ms p95. The first pass still failed the latency
gate.

Across the first 408 dense requests, cached mappings supplied 83.1%
of requested ordinals. Of the 53 requests taking at least 795 ms, 44
had a hit rate below 50%. The 335 requests with at least 98% hits had
304 ms p95. The 52 with less than 2% hits had 1,887 ms p95. HBC child
expansion also had outliers. These associations alone cannot establish
the cause of a cache miss or predict the benefit of a change.

The next timing comparison adds `--ordinal-first-fill --ordinal-scope`
to the owner slab timing arm. The second option limits the primary
snapshot cache key to memtables which can contribute a mapping or
tombstone for the index. It keeps the pinned run version and namespace
in the key. Both switches are opt-in. The timing protocol excludes
profiling and measures the first dense pass before repeating queries.

### Scoped ordinal mappings on a fresh replacement

The first uninstrumented run at `933b200150` added `--ordinal-first-fill`
and `--ordinal-scope` to the owner slab timing arm. It used the frozen
workload and 6,000 read IOPS. The previous setup attempt stopped before
ingestion because a public harness module was missing.

The database acknowledged 3,901,463 replacement rows in 3,434.1 seconds
and reached full coverage 7.7 seconds later. Throughput through coverage
was 1,133.6 rows/s, up 15.55% against the uninstrumented `4002bd7aec`
control. Write p95 was 184.0 ms. All 408 baseline and 6,884 concurrent
replacement-window searches completed with zero skips, errors, empty
responses or ineligible hits. Concurrent p95 was 96.6 ms.

| First scored pass | p95 (ms) | Recall@20 |
| --- | ---: | ---: |
| Lexical | 206.8 | 13.69% |
| Dense | 687.7 | 23.60% |
| Hybrid | 1,616.3 | 26.17% |

Dense p50, p99 and maximum were 297.1, 2,495.7 and 6,648.2 ms. The
comparison with the earlier control gives a paired question-bootstrap
95% interval of −61.59% to −23.03% for the change in p95 and −5.87 to
+0.30 percentage points for recall. The point estimate missed the 26%
recall requirement. Only 20 of 408 ordered page lists matched between
these independently built indexes. Repeating the queries after restart
of this build reproduced every list on all three passes, with p95 of
393.7, 98.6 and 98.6 ms. Restart verification completed in 14.36 seconds.
The paired intervals describe variation across questions for these two
builds. They do not account for variation across indexing runs.

From baseline through cutover the guest reported 11,245,294 reads
(101.26 GB) and 435,465 writes (125.76 GB). Peak cgroup memory through
cutover was 7.54 GB, including file cache. Retained size after restart
was 24.79 GB. The log also contained five artifact repair allocation
warnings. The run did not isolate their causes.

For a separate correctness check, add `--verify-ordinal-control` to a
window-enabled candidate timing run. It runs after the regular restart
checks and all measurements, using the same stopped disposable volume
and image. The second process disables snapshot ordinal ranges, windows,
first-fill admission and scoped reuse. Each of the 408 requests uses the
same filter and tenant policy. Check eligibility across up to 100 hits
and require the same ordered top 20 distinct pages as the original dense
pass. Require positive mapping work and no cache hits or window lookups.
On failure the runner retains the stopped database. The check cannot
isolate tree construction effects across independent loads.

### Replay scheduling and recall on synthetic data

The durable sequence can advance while Antfly indexes a replay window.
The HBC policy checks how many new rows are ready, whether catch-up is
already active and how far the window trails durable writes. Consequently
an asynchronous build can choose to construct and attach new leaves at
different points even when the input order and query settings are fixed.

To separate this effect from read-time cache admission, we used the
standalone Antfly database fixture at `16732c6ce6` on arm64 macOS.
The fixture inserts a fixed set of rows and then updates all rows once.
Each revision has eight filtered queries over four-bit cosine HBC with
128-dimensional synthetic vectors. We counted how many of the 80 exact
top-ten neighbors appeared in the approximate results at each revision.

| Rows | Replay scheduling | Baseline matches, load / update | Treatment matches, load / update |
| ---: | --- | --- | --- |
| 8,192 | Fixed | 63 / 51 twice | 63 / 51 twice |
| 8,192 | Asynchronous | 60 / 57 then 63 / 51 | 63 / 51 twice |
| 16,384 | Fixed | 51 / 52 twice | 51 / 52 twice |
| 16,384 | Asynchronous | 54 / 53 twice | 54 / 53 twice |

Build with `zig build install-memory-cycle-bench -Doptimize=fast -Dstrip=true`
from the Antfly `zig` directory. Start each arm in a fresh process without
inherited Antfly settings. Set the following environment variables, replacing
the row count for the second cohort.

```sh
export ANTFLY_BENCH_MEMORY_ROWS=8192
export ANTFLY_BENCH_MEMORY_CYCLES=2
export ANTFLY_BENCH_MEMORY_FILTERED=1
export ANTFLY_BENCH_MEMORY_PAIRED=1
export ANTFLY_EXPERIMENT_DENSE_REPLAY_SUBTREES=1
export ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS=1
export ANTFLY_EXPERIMENT_ORDINAL_EXPAND=1
export ANTFLY_EXPERIMENT_ORDINAL_MIB=64
export ANTFLY_EXPERIMENT_HOT_POSTING_MIB=320
export ANTFLY_EXPERIMENT_LSM_RELEASE_MIB=128
```

For fixed replay, also set `ANTFLY_BENCH_MEMORY_TRUTH=1`. This seeds the
first 64 rows independently and holds back replay for the remaining writes
until submission ends. For treatment, add `ANTFLY_BENCH_MEMORY_PAGE_CLASS=1`,
`ANTFLY_BENCH_MEMORY_RECYCLE=1`, `ANTFLY_EXPERIMENT_ORDINAL_FIRST_FILL=1`
and `ANTFLY_EXPERIMENT_ORDINAL_SCOPE=1`. Use
`zig-out/bin/memory-cycle-bench --require-no-skips` and take the two
`memory_paired` records. We ran fixed baseline, fixed treatment, asynchronous
baseline and asynchronous treatment, then reversed that order.

Within each index the fixture compared two admission levels on the same
queries. All 256 paired queries preserved ordered IDs and scores.
Equal neighbor counts across builds alone would not establish ordered
equality. The small cohorts show sensitivity to replay boundaries. They
cannot quantify how much of a change in judged OfficeQA page recall
comes from construction.

### Repeat with the same binary, inputs and settings

Both fresh builds at `933b200150` used the exact same stripped Linux
executable, 6,000 read IOPS and identical settings. The SHA-256 of the
binary was `51f2a548a9bc58d3fac03a4f89eb664b6b07645800eee7535de3441bdd7fc109`.
Each indexed 3,901,463 replacement rows and served all 408 baseline
requests. The comparison below predates the extra uncached control.

| Metric | First build | Second build |
| --- | ---: | ---: |
| Last acknowledgement (s) | 3,434.1 | 3,309.5 |
| Additional time to coverage (s) | 7.7 | 223.5 |
| Throughput through coverage (rows/s) | 1,133.6 | 1,104.3 |
| Write p95 (ms) | 184.0 | 183.7 |
| Completed during replacement | 6,884 / 6,884 | 7,066 / 7,066 |
| Serving p95 during replacement (ms) | 96.6 | 89.0 |
| First lexical p95 (ms) | 206.8 | 203.6 |
| First dense p50 / p95 / p99 (ms) | 297 / 688 / 2,496 | 706 / 3,206 / 3,709 |
| Dense requests at or above 795 ms | 18 / 408 | 201 / 408 |
| Dense recall@20 | 23.60% | 26.23% |
| First hybrid p95 (ms) | 1,616.3 | 2,458.1 |
| Hybrid recall@20 | 26.17% | 28.86% |
| Recovered dense p95 by pass (ms) | 394 / 99 / 99 | 404 / 134 / 104 |
| Read / write operations through cutover | 11,245,294 / 435,465 | 10,380,059 / 429,759 |
| Read / write GB through cutover | 101.26 / 125.76 | 89.75 / 122.58 |
| Peak cgroup GB through cutover | 7.54 | 7.48 |
| Peak filesystem growth / retained GB | 25.60 / 24.79 | 28.49 / 23.10 |
| Artifact repair allocation warnings in retained logs | 5 | 7 |

Both builds had zero dropped, empty, erroneous or ineligible serving
responses. Every recovery pass returned all 408 ordered page lists from
its own first pass. Page recall therefore stayed constant after restart.
Between builds, only 19 lists matched. The change in first-pass recall
was +2.62 percentage points (paired 95% interval +0.03 to +5.81).
The p95 change was +366% (+207% to +603%). The intervals resample
questions on these two trees. Neither metric estimates the effect of
enabling a flag since both runs enabled the same flags.

Neither build met both the recall and latency criteria. The faster
acknowledgement rate on the second run also hid a longer indexing tail.
No default change is justified by this pair alone.
