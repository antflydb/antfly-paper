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

The independent Antfly v0.3.8-rc.5 and PostgreSQL repetition uses the same frozen corpus, readiness probe 284, two scheduled reads per second, retrieval depth 100 and scoring depth 20. Antfly readers use API keys and writes use `sync_level=write`. PostgreSQL readers use tenant roles with row-level security. The campaign records each arm's terminal receipt, including unsuccessful attempts. The full-corpus native PDF-to-passage comparison remains pending.
