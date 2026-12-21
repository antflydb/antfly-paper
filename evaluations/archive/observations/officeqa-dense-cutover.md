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
