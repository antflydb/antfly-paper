# OfficeQA Pro v2 full-corpus PDF comparison

The frozen corpus contains 1,435 PDFs and 118,524 physical pages. Each page has an image vector. Extraction and chunking produced 1,588,622 passages. Replicating records into their authorized tenant views yields 290,936 image rows and 3,901,463 passage rows. Both generations use 768-dimensional EmbeddingGemma 2 vectors. Publisher text supplies OCR fallback. The database trials reuse all document and query vectors.

On December 1, 2026, verification reproduced the frozen cohort fingerprint `a42e9bdaba4fcbdeb52950b0bc1868e9f9ef6ad4b1b6876929802ba341563105` and checked the SHA-256 of all 2,870 generation shards. Each database trial serves scoped readers on A while constructing B, probes B for an eligible result, switches the application reader, and scores page rankings. The native PDF fixture separately exercises database-managed extraction, chunking and index-alias cutover.

## Prior full-scale attempts

| Subject | Retained evidence | Limit on interpretation |
| --- | --- | --- |
| Antfly v0.3.3, frozen | The HTTP client timed out querying the candidate before cutover. | No complete post-cutover rankings. |
| Antfly v0.3.8-rc.3, frozen | The load generator dropped 13 of 408 baseline arrivals when all eight client slots were occupied. During replacement, all 12,570 scheduled arrivals were recorded without read errors or observed eligibility violations. The run produced post-cutover rankings. | The baseline failed the error-free serving criterion. |
| PostgreSQL, shared-table RLS | Both generations were inserted. The post-cutover lexical replay was paused. | The retained attempt has no terminal receipt. The separate partition control encountered a PostgreSQL TOAST data-corruption error in its own database. |
| LanceDB, frozen | Both generations and post-cutover rankings completed. The baseline recorded 408 reads without errors. During replacement, the load generator dropped 3 of 2,285 arrivals when all eight client slots were occupied. The scored rankings contained no ineligible results. | The replacement failed the error-free serving criterion. |
| OpenSearch, frozen | The HTTP client timed out querying the candidate before cutover. | No complete post-cutover rankings. |
| Vespa, frozen | A document feed request returned HTTP 504 during loading of B. | No completed cutover or post-cutover rankings. |

## Matched full-corpus run on Wolfspider

Both engines used the verified frozen inputs, readiness probe 284, two scheduled reads per second, retrieval depth 100 and scoring depth 20. Antfly used API-key readers and `sync_level=write` with a separate searchable-coverage check. PostgreSQL used tenant roles with row-level security. These database runs reused publisher text and cached embeddings. The native PDF fixture measures the configuration-driven pipeline separately.

The latest completed run for each engine finished the 408-read baseline and cut over from 290,936 searchable image rows to 3,901,463 searchable passage rows. The post-cutover probe returned eligible pages. Each engine completed lexical, dense and hybrid rankings for all 408 scoped queries with zero ineligible pages.

| Engine and scheduler | Scheduled during replacement | Completed | Dropped at eight in-flight requests | Unaccounted slots |
| --- | ---: | ---: | ---: | ---: |
| PostgreSQL v2 | 397,366 | 369,618 | 27,748 | 0 |
| Antfly v3 | 18,140 | 18,056 | 84 | 0 |

Both runs accounted for every scheduled arrival. The client dropped arrivals when all eight slots were occupied. Every dispatched read returned eligible pages. The runs used successive scheduler versions and span their respective replacement windows. The aggregate JSON also preserves the earlier Antfly attempt, which missed one scheduled arrival.

The retained trial receipts also record the monotonic elapsed time from immediately before B creation through searchable coverage and a successful scoped probe (`b_ready_seconds`). The last acknowledged write has its own clock (`b_writes_complete_seconds`). Both exclude vector generation. The table gives nearest-rank percentiles of `completed - arrival` for successful dense reads on A scheduled during each build. The arrival counts above include capacity drops.

| Engine and scheduler | Last B write (h) | B ready (h) | A read p95 (ms) | A read p99 (ms) |
| --- | ---: | ---: | ---: | ---: |
| PostgreSQL v2 | 55.11 | 55.19 | 4,895 | 10,885 |
| Antfly v3 | 2.50 | 2.52 | 389 | 1,017 |

In the latest Antfly run, median arrival-to-completion time was 73 ms before replacement and 75 ms during it. Dense call p95 rose from 258 to 385 ms. During replacement the dispatch-delay p95 was 18 ms, and the dense call occupied 99.7% of total elapsed time across the slowest 5% of completed reads. PostgreSQL dense call p95 rose from 52 ms to 4,779 ms, with dispatch-delay p95 of 149 ms during replacement. The call timer wraps the client adapter's search, including transport and response handling. Stage percentiles are calculated separately. The receipt does not divide this interval into server execution, wait time and transport.

Over 97% of each interval elapsed before the final write acknowledgement. Antfly ran natively on the Mac. The campaign launcher allocated four vCPUs and 8 GiB to the PostgreSQL Linux VM on that host. The PostgreSQL adapter used batched inserts into a shared RLS table with its HNSW index already present. These times characterize the tested load paths. The receipts do not isolate the cost of any individual write or index operation. [Loader and clocks](../compare.py) · [Database adapters](../engines.py)

| Citation recall@20, 90 original questions | Image dense A | Passage dense B | Passage lexical B | Passage hybrid B |
| --- | ---: | ---: | ---: | ---: |
| PostgreSQL v2 | 9.37% | 11.78% | 0.14% | 11.71% |
| Antfly v3 | 11.28% | 18.43% | 8.84% | 18.99% |

The aggregate receipts include result digests and scores for the separate 408-query tenant-scoped population. The full-corpus trials reused frozen vectors. Full-corpus native PDF processing and independently adjudicated real-page graph accuracy remain unreported. [Aggregate receipts](officeqa-pdf-full-rc5.json)

### Read latency across the two Antfly attempts

Both attempts used the same Antfly binary and frozen query vectors. The latest scheduler reduced the during-build p95 delay before dispatch from 150 to 18 ms. Dense search call p95 increased from 45 to 385 ms. All 408 query variants had a higher median dense call time in the latest attempt. The median of their individual slowdown ratios was 4.88. The archived server logs contain 504 background durable-job `StorageBusy` and 644 `Timeout` warnings in the latest attempt, compared with 63 and 84 in the earlier attempt. These are whole-attempt counts over different durations. The timed reads lack request-level server traces that would attribute their latency to those jobs. The manuscript uses the latest completed attempt for this workload. [Stage aggregates and receipt digests](officeqa-pdf-full-rc5.json)

The five-engine encoder replacement used a different representation and measured sequential lexical and dense calls with client fusion. Its [authentication and lexical controls](../COMPARABILITY.md) and [native hybrid optimization measurements](officeqa-hybrid-1814.md) document the earlier experiments.
