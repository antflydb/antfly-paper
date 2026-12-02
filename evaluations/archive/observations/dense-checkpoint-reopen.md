# Dense checkpoint publication after reopen

On an encrypted clone of the 3,901,463-row passage index, a previous serving replay published a 1.16 GB base checkpoint. After eight small deltas accumulated it started another full build with 122 bytes of WAL and zero measured obsolete scan bytes. The follow-up compared checkpoint policies on one ReleaseFast binary, release-branch commit `039ae4baf68f6c31c1b2007f7b409d52f027115f`, SHA-256 `9c4e5e8dee7bfea9e44c689497f53a63c4d849c3554efa016aa6988762f2c981`. [Main PR #1940](https://github.com/antflydb/antfly/pull/1940) · [Release-branch PR #1941](https://github.com/antflydb/antfly/pull/1941)

Each run started from a fresh database clone. The client issued 408 frozen tenant-scoped dense queries immediately after reopen, then repeated them warm, at retrieval depth 100. The control disabled suffix folding. The two treatments enabled folding with either the default 4 ms foreground pause or an experimental 12 ms pause. Both granted 4 ms work slices at cooperative boundaries. The second block reversed the first block's order.

| Run order | Policy | First-pass p95 (ms) | Warm p95 (ms) | Queries completed at overdue full publication | Small suffix folds published on target index |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | Control | 2,492 | 116 | 23 | 0 |
| 2 | Fold, 4 ms | 1,471 | 102 | 193 | 2 |
| 3 | Fold, 12 ms | 1,133 | 158 | Canceled at shutdown after 816 | 0 |
| 4 | Fold, 12 ms | 1,230 | 274 | 36 | 0 |
| 5 | Fold, 4 ms | 2,562 | 408 | 25 | 1 |
| 6 | Control | 6,862 | 1,539 | 43 | 0 |

Both default-pacing runs published the overdue full checkpoint during traffic. Later, each qualifying eight-delta chain collapsed to one delta against the retained base. The three published segments were 296,789, 495,083 and 176,443 bytes. All three folds occurred during warm queries. Neither control reached that later trigger. The controlled storage regression separately verifies retention of the original base, pinned readers, deletes, a concurrent WAL tail and recovery after reopen.

All 4,896 queries returned 100 distinct hits in descending score order. Independent cosine recomputation matched all 489,600 returned scores within 0.00001 (maximum absolute error 0.00000024). No run reported an out-of-space consolidation failure. The 12 ms setting failed the publication criterion once. The measured benefit of the default policy is the small write at the depth limit. Control latency varied substantially across the two runs.
