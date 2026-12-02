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

| Measurement | Antfly v0.3.8-rc.5, scheduled reads v2 | PostgreSQL/pgvector, scheduled reads v2 |
| --- | --- | --- |
| Image generation A | 290,936 searchable rows | 290,936 writes acknowledged |
| Passage generation B | 3,901,463 searchable rows | 2,627,712 of 3,901,463 writes acknowledged at the December 2 audit |
| Cutover | B encoder probe returned eligible pages | Pending |
| Baseline reads | 408 scheduled, 408 completed | Pending terminal receipt |
| Reads during replacement | 10,196 scheduled, 10,195 dispatched and completed | Pending terminal receipt |
| Eligibility | Zero ineligible pages on observed traffic and on all three post-cutover modes, 408 scoped queries per mode | Pending terminal receipt |

The Antfly run produced its final rankings and failed the all-arrivals criterion. The sole missing slot fell 35 ms before readiness, at the end of the scheduling window. All dispatched migration reads returned pages, with zero request errors. For the 90 original questions, citation recall@20 was 11.28% for image-dense A and 16.42% for passage-dense B. B lexical and B hybrid scored 8.84% and 17.20%. The 408 scoped variants are a separate evaluation population. [Audited aggregate receipt](officeqa-pdf-full-rc5.json)

The corrected v3 scheduler dispatches every arrival due before readiness and records dispatch lag. A fresh Antfly migration window is queued behind PostgreSQL. A passing, complete PostgreSQL v2 receipt is reusable under its original protocol label. Any v3 repetition is reported separately. The full-corpus native PDF pipeline and independently adjudicated real-page graph accuracy remain unreported.
