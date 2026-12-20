# OfficeQA Pro v2 full-corpus PDF comparison

The frozen corpus contains 1,435 PDFs and 118,524 physical pages. Each page has an image vector. Extraction and chunking produced 1,588,622 passages. Replicating records into their authorized tenant views yields 290,936 image rows and 3,901,463 passage rows. Both generations use 768-dimensional EmbeddingGemma 2 vectors. Publisher text supplies OCR fallback. The database trials reuse all document and query vectors.

On December 1, 2026, verification reproduced the frozen cohort fingerprint `a42e9bdaba4fcbdeb52950b0bc1868e9f9ef6ad4b1b6876929802ba341563105` and checked the SHA-256 of all 2,870 generation shards. Each database trial serves scoped readers on A while constructing B, probes B for an eligible result, switches the application reader, and scores page rankings. The native PDF fixture separately exercises database-managed extraction, chunking and index-alias cutover.

## Earlier five-engine campaign

These attempts preceded the paired full-corpus evaluation of the two remote-PDF pipelines. Client-capacity drops count scheduled arrivals that were never dispatched. Request errors and eligibility refer to dispatched reads.

| Subject | Retained evidence | Limit on interpretation |
| --- | --- | --- |
| Antfly v0.3.3, frozen | The HTTP client timed out querying the candidate before cutover. | No complete post-cutover rankings. |
| Antfly v0.3.8-rc.3, frozen | The load generator dropped 13 of 408 baseline arrivals when all eight client slots were occupied. During replacement, all 12,570 scheduled arrivals were recorded without read errors or observed eligibility violations. The run produced post-cutover rankings. | Baseline coverage excludes the 13 dropped arrivals. |
| PostgreSQL, shared-table RLS | Both generations were inserted. The post-cutover lexical replay was paused. | The retained attempt has no terminal receipt. The separate partition control encountered a PostgreSQL TOAST data-corruption error in its own database. |
| LanceDB, frozen | Both generations and post-cutover rankings completed. The baseline recorded 408 reads without errors. During replacement, the load generator dropped 3 of 2,285 arrivals when all eight client slots were occupied. The scored rankings contained no ineligible results. | Replacement coverage excludes the three dropped arrivals. |
| OpenSearch, frozen | The HTTP client timed out querying the candidate before cutover. | No complete post-cutover rankings. |
| Vespa, frozen | A document feed request returned HTTP 504 during loading of B. | No completed cutover or post-cutover rankings. |

## Paired full-corpus run on Wolfspider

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

### Follow-up with concurrent PostgreSQL reader sessions

The historical RLS adapter shared one psycopg connection per tenant across eight client workers. During the full build, 16,801 of the slowest 18,481 completed reads (91%) were dispatched while an earlier read for the same tenant was outstanding. None of the 408 baseline reads overlapped an earlier same-tenant read at dispatch. The historical call timer includes connection serialization, SQL execution, transport and fetch.

The full-run PostgreSQL container was ephemeral. For the connection control we built a 20,903-row image index from the first 8,192 frozen A records and their tenant views. Each arm wrote the same 4,096 B rows in 64 batches while serving 32 queries at two arrivals/s and four bursts of eight same-tenant queries. Both pool sizes used the same A table and RLS roles, with strict HNSW iterative scan set once per session. The control rotated pool size in the order 1, 8, 8, 1. All 256 reads returned eligible hits and identical ordered results for each repeated query.

| Sessions per tenant | Paced read p95 (ms) | Burst read p95 (ms) | Burst pool checkout p95 (ms) |
| --- | ---: | ---: | ---: |
| 1, first arm | 37.8 | 42.3 | 36.4 |
| 8, second arm | 35.9 | 15.6 | 0.008 |
| 8, third arm | 30.0 | 13.1 | 0.008 |
| 1, fourth arm | 28.9 | 41.1 | 37.2 |

Eight sessions reduced burst checkout p95 to 0.008 ms. Execute-through-fetch p95 increased from 7.9–8.6 ms to 12.8–15.3 ms with concurrent SQL, while end-to-end burst latency fell. At two arrivals/s the end-to-end p95 ranges overlapped. The pool control establishes a mechanism and its size on the sample. It supplies no correction factor for the full-corpus p95. [Control runner](../postgres_pool_replay.py) · [Aggregate receipts](officeqa-full-reader-controls.json)

### Profiled Antfly image reads during passage writes

On a disposable copy of the completed Antfly database we verified searchable coverage of all 290,936 A image rows. We used the original binary and scoped API keys, warmed every sixth query from the 408 evolved variants, and repeated those same 68 dense queries at two per second in four phases. In the middle two phases a writer loaded frozen passage rows into a fresh table in committed batches of 128. The writer acknowledged a batch before the first measured read and continued until the reads drained. All 272 profiled calls completed with eligible results and identical ordered IDs and scores for each repeated query. The diagnostic queued scheduled work behind eight workers. Its call clock starts at dispatch. The paper's full trial used a capacity cap and included dispatch delay in read latency.

| Foreground writer | A calls | B rows acknowledged | Profiled call p95 (ms) | Calls over 500 ms |
| --- | ---: | ---: | ---: | ---: |
| Before writes | 68 | 0 | 48.9 | 0 |
| First build | 68 | 27,522 | 11,602.3 | 8 |
| Second build | 68 | 20,352 | 61.4 | 0 |
| After writes | 68 | 0 | 10,759.7 | 8 |

In the first build, one dense-search profile recorded 12.70 s, including 8.44 s in native vector leaf lookup and 4.25 s in child expansion. The corresponding post-write profile recorded 12.10 s, including 8.73 s and 3.34 s in those stages. Leaf scoring took 7 ms and 26 ms on those calls. The timers measure wall time in each code path. They cannot separate lock wait, I/O and CPU. No logged maintenance-job or constraint-deferral warning overlapped either group of slow calls. The second build recorded eight such warnings and zero calls over 500 ms. The post-write phase could still include background work. These profiles localize a reproduced stall and do not attribute the original campaign's p95 to a particular lock or job. [Aggregates and receipt digest](officeqa-full-reader-controls.json)

The same four phases ran on the published v0.3.9-rc.4 binary using a new clone of the same original snapshot and the same frozen queries. Its dispatch-to-completion p95s were 48.4, 45.7, 41.3 and 46.1 ms, respectively. The two active writers acknowledged 18,177 and 20,608 passage rows. An initial attempt stopped at a retryable HTTP 429. The repetition honored the server's backoff policy and received zero such responses. All 272 reads returned eligible hits. Each query retained its ordered ID-and-score fingerprint across the four phases within that binary. The 12-second stall did not recur in this short run. The slowest candidate call took 972 ms before foreground writes, with 6.9 ms inside the profiled dense stage. Different acknowledged write counts and a single completed sequence per binary limit the performance comparison. [Candidate release](https://github.com/antflydb/antfly/releases/tag/v0.3.9-rc.4) · [Stage aggregates](officeqa-full-reader-controls.json)

An independent fresh-clone replay of the same 68 queries reproduced all per-query ID-and-score digests for each release. Across releases, the median Jaccard similarity of the top-100 ID sets was 1.0, but only 1 of 68 top-20 page lists matched in order and 34 first pages matched. Dense citation recall@20 on these 68 scoped image queries was 18.64% on v0.3.8-rc.5 and 18.39% on v0.3.9-rc.4. Both versions returned zero ineligible hits. These scores cover the diagnostic sample. The manuscript's full-corpus results use the measured campaign.

We also checked ordering against the input vectors. For each query we intersected the two top-100 ID sets, L2-normalized the frozen image and query vectors in float64, and recomputed cosine similarity. Across 335,854 within-query candidate pairs whose similarities differed by more than 0.000001, v0.3.8-rc.5 ranked 5,754 pairs out of cosine order and v0.3.9-rc.4 ranked zero out of order. This verifies the ordering of returned common candidates. It does not test recall against an exhaustive nearest-neighbor search. The newer release includes the change to return source-scored HBC results. [Dense-search backport](https://github.com/antflydb/antfly/pull/1931)

### Dense serving qualification on the full image index

The release check serves all 408 frozen tenant/filter queries against 290,936 restored image rows. The reader uses scoped API keys, requests 100 dense candidates, and schedules two reads per second with an eight-request limit. A separate passage table receives 176 batches of 128 frozen rows at `sync_level=write`. The writer-admitted protocol times the first committed batch separately, then serves the same 408 queries while offering the remaining 175 batches. Qualification requires a write acknowledgement in each quarter of the read window, completion of every read before the last acknowledgement, searchable coverage of all 22,528 passage rows, and stable eligible rankings. This diagnostic also applies a one-second scheduled-read limit. The full-corpus migration results above retain their original protocol.

In one v0.3.9-rc.4 trial, 28 reads exceeded one second during writes. HTTP p95 was 1,151 ms, p99 was 2,282 ms, and the slowest call took 3,426 ms. One delta checkpoint spent 1,210 ms opening readers on the writer thread against 1.16 GB of retained segments. This identifies work that can hold up publication. The release log lacks the request-level timing needed to assign each slow call to a checkpoint.

A separately profiled run acknowledged 186,241 passage rows with an unpaced writer. All 408 reads completed. HTTP p95 was 44 ms and the slowest call took 731 ms. Antfly reported 707 ms for that request and 6.6 ms inside dense search. A host stack sampler started after the request was already slow. A separate restored first-batch control accepted a write at both 256 and 65,536 open descriptors. An earlier run at 256 descriptors exhausted its retry window with `table_backpressured`. The lower limit alone did not reproduce that failure.

The following matched controls used the same released binary and separate clones of the same database. The staging override moves reader preparation to a worker for every checkpoint. The default and staged runs both passed the read-under-writes gate.

| Release configuration | First write ACK (s) | First-write retries | During-write HTTP p95 / p99 / max (ms) | Write ACKs by quarter | Foreground reader-open p95 / max (ms) |
| --- | ---: | ---: | ---: | --- | ---: |
| Default | 0.083 | 0 | 48.4 / 79.2 / 203.8 | 43 / 41 / 43 / 43 | 9.700 / 110.434 |
| Stage all readers | 382.869 | 319 | 46.2 / 67.7 / 78.0 | 43 / 42 / 42 / 40 | 0.005 / 0.025 |

The reader-open statistics cover 129 default and 150 staged delta checkpoints with at least 64 MiB of retained plus newly written segment data. Each trial indexed all 22,528 rows. All 408 baseline and concurrent reads per trial returned identical candidate orders and scores. Recomputed cosine similarities found zero inversions among 2,019,295 non-tied pairs per baseline, with zero duplicate or out-of-scope hits. A single matched pair establishes the measured checkpoint cost and preserves an example of the variability in end-to-end latency.

The staged control recorded no change in the sampled resource hard-limit rejection or text-merge backpressure counters while its first batch awaited admission. An earlier blanket-staging attempt completed all writes after the read window and failed the overlap gate. The initial Antfly patch staged deltas above a size threshold and added a rate-limited log for the underlying write-pressure class. [Qualification receipts](officeqa-dense-serving-qualification.json) · [Antfly implementation](https://github.com/antflydb/antfly/pull/1997)

On the first PR build (`af39c60701`), the 64 MiB cutoff left 14 smaller deltas on the writer. The largest of their foreground reader-open times was 1,250 ms. All 257 larger deltas stayed at or below 0.010 ms. The first write committed in 77 ms and the test recorded zero write retries. During writes, HTTP p95/p99/max was 1,109/2,018/3,300 ms, with 24 reads exceeding one second. All 408 completed before the last write and kept their original ordered IDs and scores. A separate first-write control on this same build with blanket staging accepted its first batch in 127 ms with zero retries.

A profiled repetition on that build had one read above one second. The 1,060 ms client call spent 1,059 ms on the server and 7.1 ms inside dense search. The corresponding routed execution and release took 1,059 ms, with 0.001 ms in routing and 0.003 ms in preparation. The timings localize that call to shard execution and release. They leave open which lock or I/O operation consumed the remaining time. The revised PR stages readers even for small asynchronous deltas. [Fix and regression test](https://github.com/antflydb/antfly/commit/523efd339fbcc5408c084ec0fd9a618d7b78b844)

Two traces connect residual latency to recovery of a separate storage owner. The release's timestamped log recorded database-open validation of the 3,901,463-vector passage index 536 ms into the 731 ms image read, with two image queries in flight. On the profiled PR build, the same index-size marker was the log line immediately preceding completion of the 1,059 ms routed call. The queries targeted the 290,936-row image index. At the traced revision, Antfly acquired the owner-registry mutex shared by its shards to lease an already-open shard and held it while a cold shard opened and recovered. This supplies a mechanism for cross-shard waiting. The traces record the open and the query, but lack a per-request registry-wait timer. [Owner acquisition](https://github.com/antflydb/antfly/blob/523efd339fbcc5408c084ec0fd9a618d7b78b844/zig/pkg/antfly/src/api/kernel_owner_source.zig#L8869) · [Storage owner open](https://github.com/antflydb/antfly/blob/523efd339fbcc5408c084ec0fd9a618d7b78b844/zig/pkg/antfly/src/api/kernel_owner_source.zig#L9096) · [Recovery marker](https://github.com/antflydb/antfly/blob/523efd339fbcc5408c084ec0fd9a618d7b78b844/zig/pkg/antfly-embedded/src/storage/db/db.zig#L48716)

Two fresh clones ran the revised default policy on the same ReleaseFast build (`523efd339f`) with the original 408-query schedule. Both runs reproduced the release's candidate order and scores on all 408 queries and had zero independent cosine inversions, duplicates, or out-of-scope candidates. The first qualified. The repeat failed the write-progress requirement.

| Revised PR trial | First write ACK (s) | Rows indexed / offered | Write retries | Write ACKs by quarter | HTTP p95 / p99 / max during the scheduled window (ms) |
| --- | ---: | ---: | ---: | --- | ---: |
| First | 0.063 | 22,528 / 22,528 | 0 | 43 / 42 / 43 / 42 | 47.5 / 83.2 / 997.0 |
| Repeat | 0.792 | 3,584 / 22,528 | 340 | 27 / 0 / 0 / 0 | 35.9 / 51.2 / 236.7 |

In the qualifying run, foreground reader-open time peaked at 0.007 ms for 23 small deltas and 0.009 ms for 154 large deltas. All 408 queries completed before the last write acknowledgement. In the repeat, the writer stopped advancing after 31.5 seconds and exhausted its 420-second retry budget. Only 63 reads completed before the last acknowledgement. Its server reported `ResourceBudgetExceeded` for the generic retryable response. The sampled resource hard-limit and text-merge counters were zero during the rejection interval. The logs identify the error class while leaving the specific denied resource unresolved. The repeat's aggregate read latency includes over 170 seconds without write progress. [Public qualification receipts](officeqa-dense-serving-qualification.json)

### Warm image queries during passage-index recovery

The owner registry previously held its mutex while a cold shard recovered its index. The change allows a query to acquire and release an already-open shard while another shard recovers. Antfly still limits recovery to one native open at a time. A deterministic two-shard test pauses the cold open, starts a second request for that shard, and runs and releases a query on the warm shard before recovery resumes. Both requests for the cold shard share one physical open. All four focused ReleaseFast tests passed. [Implementation and test](https://github.com/antflydb/antfly/blob/dd6e2ed04290c153f18ec79519dad756161a7970/zig/pkg/antfly/src/api/kernel_owner_source.zig#L138)

One control and two candidate trials each restored a fresh copy of the same private snapshot on Wolfspider. They used the writer-admitted protocol above. The control was the previous PR binary (`523efd339f`). Both candidate trials used the same ReleaseFast binary from a clean, detached checkout of `dd6e2ed042`. The table gives HTTP latency during the scheduled read window. The one-second budget includes dispatch delay, and the last two columns show write coverage and overlap.

| Trial | HTTP p95 / p99 / max (ms) | Reads over 1 s | Passage rows indexed | Reads completed before last write ACK |
| --- | ---: | ---: | ---: | ---: |
| Control | 278.6 / 568.6 / 979.5 | 0 / 408 | 22,528 / 22,528 | 408 / 408 |
| Candidate 1 | 74.5 / 248.9 / 451.1 | 0 / 408 | 21,760 / 22,528 | 404 / 408 |
| Candidate 2 | 67.9 / 110.9 / 785.1 | 0 / 408 | 22,528 / 22,528 | 408 / 408 |

The control and candidate 2 passed all gates. Candidate 1 acknowledged writes in every quarter, then exhausted its retry budget after 190 retries. Eight rate-limited log entries reported `ResourceBudgetExceeded`. The sampled hard-limit rejection counter stayed at zero. All three runs reproduced the control’s ordered candidates and scores for every query. Each run had zero inversions among 2,019,295 non-tied cosine pairs, zero duplicate hits and zero out-of-scope hits.

The qualified candidate’s slowest read completed 24.785 s into the concurrent window. A second read completed at 24.791 s. The log observer saw the recovery marker for the 3,901,463-vector passage index at 24.806 s, and a concurrent write received its acknowledgement at 24.819 s. Neither the control nor candidate 1 recorded that marker during the read window. The regression test establishes that the registry permits a warm query during a paused cold open. These workload traces lack per-request lock-wait timing, so they cannot attribute the remaining 785 ms or establish a general maximum. Two preliminary mixed-revision trials were excluded. [Aggregate receipts and binary digests](officeqa-owner-registry-qualification.json)

#### Retained writer failure and read timing

After restart, a clone of candidate 1 still had 21,760 indexed passage rows. The first missing batch and a single new vector-bearing row both failed. Text-only insertion on the same table, a replay of an existing vector, and a vector write to a fresh table succeeded. Antfly’s allocator denied a 27,173,056-byte allocation while constructing a write-ahead log (WAL) successor. It also denied a 144-byte allocation with 23 bytes left in the 384 MiB source-vector budget. The public metrics at this revision omitted that budget. A new regression reproduces the failed append after restart with a WAL larger than 4 MiB and 3 MiB of available budget. Sharing the recovered WAL between readers and the writer passes the same test. [Fix and regression evidence](https://github.com/antflydb/antfly/pull/2003)

A diagnostic build timed storage-owner acquisition separately from search. Before writes began, two warmed image queries spent 890 ms and 387 ms acquiring the owner, then 11 ms each searching. Both finished within 30 ms of the observer seeing the passage database finish opening. During writes, the slowest HTTP request took 288 ms, including 274 ms acquiring the owner and 12 ms searching. All 408 reads finished before the last write acknowledgement and all 22,528 passage rows became searchable. These timings describe the instrumented control.

A second instrumented control counted admission attempts. Its slowest baseline request took 1,120 ms over HTTP, including 1,107 ms acquiring the already-warm owner. Of 330 attempts, 328 encountered a pending owner transition and 327 observed another shard opening. Catalog lookup took 0.01 ms. That request exceeded the one-second gate. During writes, the slowest HTTP request took 246 ms, and all 408 reads and 176 write batches completed. One 225 ms acquisition during writes observed no other shard opening. The before-write and during-write tails therefore warrant separate measurements.

A regression pauses recovery on one shard while an inspection holds an exclusive lease on a warm shard. It checks that the warm query is excluded during configuration, then verifies that the inspection can publish its flags, downgrade, and let the query execute before recovery resumes. All four related owner-admission tests passed. [Antfly PR #2003](https://github.com/antflydb/antfly/pull/2003)

#### Repeated qualification after WAL sharing and owner admission changes

Each ReleaseFast trial restored the same snapshot and ran the same 408 tenant-scoped dense reads before and during passage writes. The WAL-only build used commit `cf1b220007` and the combined build used `6ff43e613d`. The table reports client-observed HTTP latency.

| Build and repetition | Baseline max (ms) | During writes p95 / p99 / max (ms) | Reads over 1 s | Qualified |
| --- | ---: | ---: | ---: | --- |
| WAL only, 1 | 912 | 58 / 182 / 298 | 0 | Yes |
| WAL only, 2 | 82 | 786 / 3,025 / 4,983 | 16 | No |
| Combined, 1 | 153 | 74 / 175 / 260 | 0 | Yes |
| Combined, 2 | 282 | 46 / 153 / 525 | 0 | Yes |

All four trials indexed 22,528 passage rows with zero write retries. Both combined trials completed all 408 concurrent reads before the final write acknowledgement and preserved baseline rankings. Two repetitions establish repeatability on this workload but leave the long-run tail uncertain. On a separate restart of the previously stalled 21,760-row database, the combined build acknowledged the first missing 128-row batch in 149 ms. Both indexes reached 21,888 rows. [Aggregate receipts and binary digests](officeqa-wal-owner-followup.json)

### Matched Linux rerun protocol

The follow-up uses one isolated Linux ARM64 guest with four vCPUs, 8 GiB RAM and a 6,000 read IOPS limit. The Docker volume and I/O controller must resolve to the same disk. The client runs on the host against a loopback port. Both engines use fresh volumes and the same frozen source, passage and query vectors, eligible readiness probe 284, two scheduled reads/s and eight in-flight slots. The two pairs run in reverse order (Antfly, PostgreSQL, PostgreSQL, Antfly). The [runner](../matched_passage_vm.py) records digests, guest resources and input fingerprints. The [report](../matched_passage_report.py) separates missed arrivals from request failures.

PostgreSQL opens eight reader sessions per tenant and generation. Both PostgreSQL layouts enforce row-level security on the parent and use 128-row COPY transactions. The partitioned variant adds a list partition per tenant without direct grants to children. Both build GIN, HNSW and metadata indexes after ingestion, inside the measured readiness window. Lexical queries match any normalized English question lexeme. Antfly uses scoped API keys and the write acknowledgement level. Searchability requires complete row counts and an eligible result. The restart probe checks both generation counts and compares ordered page results for the selected dense probe. It does not check every stored vector.

The 250,000-row pilot uses all 290,936 image rows and stops after a prefix of B. Pilot receipts are excluded from paper retrieval and full-build estimates. Keep the historical results above separate until the matched campaign is complete.

### PostgreSQL layout pilot

The [aggregate pilot receipts](officeqa-pg-layout-pilot.json) cover one run per layout, shared first, using the pinned PostgreSQL client. Both loaded the complete image index, then the first 250,000 expanded passage rows. Both passed the 408-read baseline and the two-generation restart check. Every scheduled read completed with at least one eligible page and no ineligible pages.

| Layout | Last write (s) | B ready (s) | A reads during build | A p95 / p99 during build (ms) | A dense recall@20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Shared | 74.18 | 94.22 | 189 | 54.96 / 66.75 | 13.14% |
| List by tenant | 74.81 | 103.35 | 207 | 48.66 / 55.56 | 14.38% |

Use tenant partitioning in the matched passage campaign. We selected it for the lower observed serving tail and the ability to build a separate HNSW index per tenant. The shared table reached readiness sooner. The recall column averages the 408 variants. Giving each of 90 questions equal weight, the partitioned minus shared difference was +1.17 percentage points (paired bootstrap 95% interval −1.49 to +4.44, 2,000 resamples, seed 1701). This pilot provides no clear evidence of a recall advantage.

The guest recorded 153 and 2,221 device reads respectively from baseline through cutover. The pilot gives little information about a full index larger than RAM. An earlier smoke run used different client versions and omitted restart validation. It is excluded from the table.
