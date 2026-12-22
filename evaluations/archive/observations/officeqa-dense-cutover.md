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
