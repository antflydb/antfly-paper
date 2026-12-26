# Versioned financial archive

The public fixture, five retrieval adapters, two graph adapters, source generator, annotations, acquisition verifier and scorers live in this repository. The corpus arm uses the gated [Databricks OfficeQA Pro v2 release](https://huggingface.co/datasets/databricks/officeqa-pro-v2). Keep corpus files, answer keys, credentials and model output outside Git.

## Reproduce the public qualification

From the repository root, on Linux ARM64 or Docker Desktop ARM64:

```sh
python3 -m unittest discover -s evaluations/archive -p 'test_*.py'
python3 evaluations/archive/qualify.py --out /tmp/archive-qualification
```

The controller builds the locked client from `evaluations/retrieval/Dockerfile`, runs each pinned engine serially in its own disposable container or embedded directory, and removes the containers on exit. Supply a fresh output directory. To include actual OCR of the versioned HTTP objects, add `--ocr-weights /path/to/antflydb/florence-2-base`. The directory is mounted read-only into the release inference service. The [document application](../head-to-head/README.md) identifies the model and model-file audit. The dependency-free graph judgments and tiny matched vectors are authored for this paper. Three source pages include two versions of the same scan. Fixture timings are diagnostics.

The matched retrieval runner builds an A index, exercises the initial tenant schema, adds integer retention years, replays queries and builds a separate physical B index under A traffic. Each engine returns lexical and dense chunk ranks. The common hybrid calculation adds reciprocal ranks with constant 60, breaks ties by chunk ID and collapses chunks to distinct physical pages. The qualification requires the expected top page in all scored cells, zero unauthorized returned pages and no missing scheduled arrivals. The original unfiltered questions use a separate logical reader and a public copy of each chunk. Physical row counts include public and tenant copies. Query embeddings in this arm are precomputed.

| Engine | Schema and serving path | Tenant enforcement |
| --- | --- | --- |
| Antfly v0.3.1 | Flexible documents, typed metadata, nullable physical sort on retention years, full text and external vectors at default search effort | Separate authenticated readers with native row filters |
| PostgreSQL + pgvector | JSONB metadata with expression indexes, generated tsvector with GIN, HNSW with iterative scan | Distinct non-owner login roles under RLS |
| OpenSearch | Explicit typed mappings, BM25, filtered Lucene HNSW | Trusted adapter supplies the filter |
| Vespa | Typed application schemas, BM25 and nearest-neighbor rank profiles | Trusted adapter supplies the filter |
| LanceDB Embedded | Arrow schema evolution, native FTS, cosine vector search, IVF_FLAT for larger tables | Trusted SDK application supplies the prefilter |

Antfly promotes the optional integer `retention_years` when the schema evolves. The evolved schema declares numeric doc values with `missing_null_policy: nulls_ordered` and physically sorts by `(retention_years, _id)`. Rows without retention keep the field absent. A waits for schema publication before updating existing rows. B starts with the evolved schema. The matched query still uses the authenticated tenant policy, an inclusive numeric range, and the configured candidate depth. The Antfly qualification writes 640 rows with absent fields and cross-tenant distractors, and verifies the complete 16 eligible row IDs, empty matches, and native candidate counts in both generations. Elapsed times are reported separately from these assertions.

A diagnostic on the restored 616,832-row OfficeQA A index compared the original schema, declared numeric doc values, and the evolved nullable sort. The 24 fixed query variants cover questions 85–88, selected after examining slow requests. For question 86 with the archive reader and six-year retention, the physical sort reduced the lexical ranking window from 1,600 to 100 and ranking passes from five to one. Across three 2-QPS replays of those variants without migration, missed arrivals fell from 12/72 to 0/72. Exact filtered vector recall@100 rose from 79.6% to 98.8%. Hybrid judged-page recall@20 fell from 21.7% to 18.6% on this selected subset. These diagnostics use stored row IDs and an exhaustive cosine oracle. The full migration campaign measures service during the B build separately. [Aggregate measurements](observations/officeqa-retention-profile.json)

The graph arm reads the same PDFs through a shared frontend. It checks a strong ETag before accepting bytes, rejects a stale conditional GET on replacement, routes scanned pages to Florence and born-digital pages to PDFium, and extracts the authored payment relations with a small deterministic vocabulary. Hybrid retrieval seeds a two-hop native Antfly graph query or indexed PostgreSQL joins. The page-level oracle checks two independent supports, correction and revocation at an intermediate vertex for two authenticated readers. Each reader's complete returned set must agree with the oracle. The frontend owns source-version changes in this arm. The database owns traversal and access control. Separate native [alias and write-barrier](../native-contracts/README.md) and [durable outbox](../head-to-head/README.md) instruments exercise generation pinning, held responses, crashes and replay.

## Prepare OfficeQA

Use Python 3.11+ and the locked evaluation client dependencies. A previously verified acquisition works without any credential. Starting with an empty directory requires an approved Hugging Face account.

```sh
cd evaluations/archive
python3 workload.py download --data "$DATA"
python3 workload.py compile --data "$DATA" --out "$WORKLOAD"
python3 corpus.py --data "$DATA" --workload "$WORKLOAD" --out "$CORPUS" \
  --models "$MODEL_URL" --weights "$MODEL_DIRECTORY"
```

The model endpoint serves the BGE A and B models specified in the document application. Point the weights option at the same mounted files. A completed per-document checkpoint includes its output SHA-256. Use the same command with `--resume` to continue an interrupted preparation. Readers require the final manifest. The compiler checks the original dataset revision, file inventory and checksums, question identities, citation bounds and agreement with document judgments. The [T9 verification receipt](observations/corpus-verification.json) covers 1,435 PDFs, 118,524 physical pages and 90 original questions. There are 823 distinct question–page pairs and 816 tenant/filter query variants with at least one eligible citation. A human visual audit of page conventions remains separate from these structural checks.

The matched arm uses publisher text with zero-based bounding box page IDs mapped to one-based physical page IDs. The raw arm uses a separate output directory and `--object-manifest refs.json` in addition to the same options. Each PDF basename maps to an immutable object URL and optional strong ETag. The reader verifies the downloaded bytes against the pinned corpus digest. Use a different URL manifest when a signed URL expires. The fixture server is a loopback-only source of authored objects. Do not publish signed URLs. For each arm the manifest records actual document, page-route and chunk counts. For elements spanning several pages, the matched frontend copies the element text to each referenced page. Pages without mapped text contribute no searchable chunks.

## Run one comparison

Use a fresh isolated deployment. Vespa deployments replace the entire application package. The repository's qualification controller provisions disposable instances. With a separate campaign deployment:

```sh
python3 compare.py postgres --endpoint "$PG_DSN" --corpus "$CORPUS" \
  --workload "$WORKLOAD" --out "$RESULT" --qps 2 --k 20 --depth 100
python3 report.py "$RESULT/result.json" --against "$PEER/result.json" --figure migration.pdf
```

On a host with the official macOS binary, `native_release.py --binary /path/to/antfly --state /path/to/new-db-directory --port 37982 --out "$RESULT" --corpus "$CORPUS" --workload "$WORKLOAD" --migration-models "$MODEL_URL"` runs the release on loopback with a fresh credential and shuts it down at completion. Keep the database on a filesystem supported for database durability. The output records platform-specific measurements separately from the Linux Docker cohort.

The corresponding engine names are `antfly`, `opensearch`, `vespa` and `lance`. Endpoints are a server URL, PostgreSQL writer DSN, or fresh Lance directory. Set `ARCHIVE_ANTFLY_AUTH` to the disposable admin credential, `ARCHIVE_VESPA_CONFIG` to its configuration server URL, and optionally `ARCHIVE_OS_AUTH` for Basic authentication. Select the same candidate depth, page budget, hardware and resource limits for paired trials. Alternate execution order. For a shared-worker inference-inclusive migration, pass `--migration-models "$MODEL_URL"`. That mode re-embeds each chunk with B inside the timed interval, compares its vector direction with the frozen independent preparation, and records model calls and elapsed time. The default measures loading precomputed vectors. Client selection of B and acknowledged row counts have different semantics from Antfly's native alias switch and persisted-vector qualification. Use the public native contracts and vector inspection tools for those claims.

The report pairs original questions and bootstraps original-question clusters. Its figure shows acknowledged B rows and A query p95 in five-second bins. Raw observations include failed requests and scheduled arrivals. Review search quality, availability, completed work and the access enforcement boundary before comparing timing.

The bulk comparison measures B separately at the last acknowledged write, complete indexing and a successful two-channel tenant query, and the first verified query after the controller switches table and encoder. Antfly uses `sync_level=write` on B and requires both full-text and vector index counts to match the expected rows. Each other adapter finalizes its indexes and checks its searchable row count. The first after-schema-change query must return eligible hits on both channels on every subject. Cutover includes that first read on the selected table. The A-only baseline and migration use the same 2 QPS schedule with eight concurrent client slots. Receipts distinguish dispatch time, lexical and dense durations, completion, and client overload. On macOS set the standalone server's soft file limit to 65536 before starting the campaign.

## Score answers and graph evidence

Run the identical single-call reader against the two raw-object systems and the oracle-page control. Rank only original questions for this arm. Include the same reader revision and context/output budgets in every run.

```sh
python3 answers.py --data "$DATA" --corpus "$RAW_CORPUS" \
  --rankings "$RESULT/a-original-hybrid.json" --model "$READER" \
  --endpoint "$CHAT_COMPLETIONS_URL" --out "$ANSWERS"
python3 answers.py --data "$DATA" --corpus "$RAW_CORPUS" --oracle-pages \
  --model "$READER" --endpoint "$CHAT_COMPLETIONS_URL" --out "$ORACLE"
python3 annotate.py freeze "$DATA/dataset-manifest.json" > sample.json
python3 annotate.py score sample.json adjudicated.json extracted.json
```

The reader receives only the question and selected page text. Gold answers remain with the digest-verified upstream scorer at zero numeric tolerance. Malformed outputs count as misses. Responses retain citations, supplied pages and token usage. Monetary cost requires the applicable dated rate card. The graph sampling command freezes physical pages independently of the questions and extraction output. Annotators record page-supported triples of subject, relation and object, including empty lists. Have independent readers adjudicate disputed identities and citations before evaluating the extractor. The authored graph fixture has separate frozen judgments. Full-corpus results and human annotations require execution and are absent from the fixture receipts.

## Evidence

The [OfficeQA archive report](REPORT.md) gives the completed full-corpus native trials, paired retrieval intervals, migration tails and coverage of the controlled fixtures.

[Observed v0.3.1 backfill trials](observations/backfill-v031.json) contain all six paired trial phase summaries, original result digests and exclusions. [Five-engine fixture quality](observations/matched-fixture.json) contains the scoped per-query results. Raw graph receipts are provided for [Antfly](observations/antfly-raw-final.json) and [PostgreSQL](observations/postgres-raw-final.json). The source used for the first T9 corpus preparation is frozen at commit `b1b372c`.

To measure extraction quality, run `extract.py --sample sample.json --corpus "$RAW_CORPUS" --model "$READER" --endpoint "$CHAT_COMPLETIONS_URL" --out "$EXTRACTION"`, then pass its assertions.json to the annotation scorer. Annotate using the same paid-for and fiscal-year relations, with a page citation for each triple. Keep annotators blind to the predictions. For the equal-page-budget retrieval ablation, run `expand.py --workload "$WORKLOAD" --rankings "$RESULT/a-after-schema-change-hybrid.json" --assertions "$EXTRACTION/assertions.json" --k 20 --out "$EXPANSION"`. This is a common application-side quality ablation over extracted facts. Its runtime excludes native graph traversal. Missing sampled evidence remains a miss. The native graph comparison is the separate two-hop experiment above.

For an existing versioned S3 bucket, install boto3 and run `s3_sources.py --inventory "$DATA/dataset-manifest.json" --bucket "$BUCKET" --prefix "$PREFIX" --out refs.json`. The resolver reads object metadata. It records each key, version ID and ETag without credentials. Pass this JSON as the corpus object manifest. Each GET names the immutable version, supplies If-Match, checks the returned version and ETag and verifies the original corpus SHA-256. Use `--endpoint` on the resolver and `--s3-endpoint` on the reader for S3-compatible deployments. The published fixture receipts used versioned HTTP on loopback.

To provision the same disposable Docker subjects for the complete prepared corpus, pass `--corpus "$CORPUS" --workload "$WORKLOAD"` to qualify.py and use a fresh output directory. It mounts only the prepared inputs, runs the engines in the requested order, and uses 100 candidates and 20 distinct returned pages. Corpus quality is reported as measured. Use `--engines` to alternate the subject order for paired trials.

Run `audit_pages.py --data "$DATA" --out "$PRIVATE_AUDIT"` to render a deterministic sample of cited physical pages and the matching publisher text side by side as separate local files. The audit form records page alignment and evidence presence independently. Keep these gated audit packets outside the public repository.

## Database-owned migration and durable outbox

Add `--managed-weights "$MODEL_DIRECTORY"` to the Docker controller to also exercise native Antfly indexing and PostgreSQL's transactional outbox on identical source chunks. This arm builds the generation inside each system. The gateway admits the empty-table configuration probe and holds actual B model work. An A reader retrieves a sentinel during the hold. A source write corrects that sentinel and revokes the old tenant, then the gateway releases the earlier work. The controller records completion counts, availability, scheduled traffic, gate events, and independent B vector probes on the resulting sentinels. The archive fixture uses real 384-dimensional BGE models. PostgreSQL returns the stored tuple to the authorized reader. Antfly's unprotected index is queried with the expected vector and its antipode, then its native alias switches the serving index and query encoder together. The separate protected-document qualification checks persisted vectors through the administrator inspection endpoint. The five-row controlled receipts are [Antfly](observations/antfly-managed.json) and [PostgreSQL](observations/postgres-managed.json). Full-corpus managed runs include two added sentinels and use a deterministic partition into the two lifecycle principals. The tenant-overlay retrieval arm separately measures overlapping permissions.

For a private, loopback HTTP source backed by the verified acquisition, run
`python3 local_objects.py --data "$DATA" --manifest "$REFS"` and pass the
resulting manifest to the raw corpus builder. This mode addresses PDF bytes by
SHA-256, supplies a strong ETag and verifies conditional reads. It measures
local HTTP acquisition. The versioned S3 protocol is available separately.

For the raw answer arm, pass `--original-only` to `compare.py` or
`native_release.py` to build generation A, check row coverage and retrieve
original-question rankings. Use the same reader endpoint, model artifact and
budgets for every set of rankings and the oracle. Increase
`--request-timeout` on `answers.py` and `extract.py` for a local reader with
long prompts. To prepare the blind human review, run
`python3 review_packet.py --data "$DATA" --sample sample.json --out "$PRIVATE_PACKET"`.
The packet includes the sampled page images, their identities, instructions and
two independent blank forms. An unread page is null. Reviewers explicitly
enter an empty list for a reviewed page with zero supported facts.

Generate a Markdown comparison from completed inference-inclusive receipts with
`python3 campaign_report.py --cohort "$PLATFORM_AND_DEPLOYMENT" first/result.json second/result.json`.
The inputs must match on corpus, retrieval budget, offered load and migration
mode. The report includes aggregate quality, request failures, missing arrivals
and each full receipt's SHA-256. The native figure can be regenerated from the
public minute bins with `migration_figure.py` and Matplotlib.

The Wolfspider raw-reader configuration uses Google's Gemma 4 E4B instruction
QAT q4_0 GGUF (`gemma-4-E4B_q4_0-it.gguf`, SHA-256
`676c35070db6dbe52f93e9c864ee0fba4eddea94b9c875d9cb10daff453fbaee`)
from revision `4b4a2c1d584be7264f87aac328a1bc739ce81b6c`. The local
llama.cpp server (build 12359, commit `b1b770d90`) uses a 32,768-token
context, one slot, and reasoning disabled. The request temperature is zero.
Answer runs use 48,000 evidence characters and 512 output tokens, extraction
uses 24,000 characters and 1,024 output tokens. The shared Florence OCR
weights have SHA-256 `523000d1759e8a61469aaf33378c6c8affe2ff107b6bbfd1b82a44b53f4bd156`.

## Fairness and replacement-encoder controls

See the [comparability audit](COMPARABILITY.md) for five-engine quality, policy boundaries, query timing and the Linux credential controls. Reproduce the public 4,096-row fixture with `python3 fairness_control.py --out controls.json`. It launches isolated Docker containers using pinned images and Python's standard library.

To repeat the database part on the prepared corpus, use `python3 corpus_controls.py --corpus "$CORPUS" --workload "$WORKLOAD" --out "$PRIVATE_RESULTS" --probe 284`. Docker needs read access to the paper tree and inputs and write access to the output directory. Each of the five configurations loads frozen B vectors and records write-call wall time inside the total build time. Two rounds reverse the arm order. This measures database, adapter and serving costs independently of B inference. The original shared-inference PostgreSQL trial can be repeated separately with `compare.py postgres --readiness-probe-ordinal 284 --postgres-lexical-control` plus the normal corpus, workload, endpoint, model service and output arguments. Its supplemental A lexical and hybrid replays use a disjunction of the distinct English lexemes on the same RLS-protected index after timing. Primary rankings retain the original parser.

For the separate cross-family experiment, prepare a fresh corpus with `corpus.py --replacement google/embeddinggemma-2`. Mount the same safetensors weights at the client and model service. The builder sends document and query task types to the release runtime, and the timed worker reads the replacement model from the corpus manifest. The authored smoke can be reproduced with `miniature.py "$FIXTURE" --models "$MODEL_URL"` followed by `native_release.py` with the fixture as both corpus and workload and the same migration model service.

### Native document ingestion and LightOnOCR

The earlier five-engine OfficeQA encoder migration uses a single Python chunker in corpus preparation. Within each physical page it splits on whitespace, takes consecutive groups of 160 words with zero overlap, keeps the short tail and assigns a stable page and chunk ID. Empty pages produce no chunks. Each engine indexes those bodies and vectors. Tenant copies reuse the prepared chunks. The controlled managed-backfill experiment also starts with these chunks. This makes page retrieval comparable across engines.

For the separate native ingestion measurement, use released Antfly standalone with the installed revision of LightOnOCR-3-0.8B and supply source URLs. The two [enrichments](lighton-enrichments.json) select native extraction with automatic OCR fallback and native stored, full-text-indexed chunks targeting 160 tokens with zero overlap. The application submits a source record. The database owns fetching, page selection, OCR and chunk publication. The object store still serves the bytes. The matched application arm uses PDFium, the same reader via the inference API and the page-local 160-word splitter. Word and native-token boundaries can differ.

With a dedicated standalone, the configured object host allowed, and a versioned URL manifest produced by the archive harness, run:

```sh
python3 native_documents.py --endpoint "$ANTFLY_URL" --table paperdocuments \
  --refs officeqa-refs.json --out private-native-receipts
```

The [three-source release check](observations/lighton-ingestion-fixture.json) includes a scan, a born-digital page and a long born-digital page. The scan selected OCR, the long page produced two native chunks, and all three source documents were searchable. The native process ran with a 6,144 MiB inference scratch budget; the default 2,048 MiB budget rejected this scan. The search check looked up one expected term per source in the full-text index. The short PDFs are the first-version ledger and appendix in `fixture_archive.py`. The long PDF was generated with `fixture.native_pdf` from 19 repetitions of the sentence “The keeper inspected each brass lantern and entered measurements into the ship ledger.”

For the application corpus, pass `--ocr-model lightonai/LightOnOCR-3-0.8B:safetensors@36d8636925327c671bd8e479c517a004f7566bd9` to `corpus.py` with a fresh output directory. Per-document checkpoints retain measured prompt and completion tokens with reporting coverage, declared unmeasured allowances, submitted pixels, OCR calls and wall time. The native receipt records attempted, selected, retained and failed OCR pages plus emitted units and chunks. The v0.3.1 native manifest does not expose equivalent token counts. Compare time from source submission through publication separately from time inside individual model calls. The fixture's timings include polling and warm-up effects.

For implementation effort, compare the application-owned steps, the running processes, and the checked-in configuration for the same requirements. Exclude dataset acquisition, assertions and measurement code on both sides. The matched application frontend here is one reference implementation shared across engines. Its size does not establish a minimum for PostgreSQL, OpenSearch, Vespa or LanceDB.

### PDF page-image to passage-index qualification

The public fixture uses the same EmbeddingGemma 2 model identity and 768-dimensional query vector for both generations. Three single-page PDFs include a scan and a page long enough for two chunks. During B backfill the client corrects the scan and moves a second source outside a reader's tenant. An API-key reader searches the live alias until the compare-and-swap completes. A fourth, two-page PDF checks page attribution after cutover. A separate control renders PNGs in the application and lets Antfly embed the images. This control uses one physical page per source row.

Use a fresh local v0.3.3 standalone on the same machine as the fixture, with both model bundles installed in its models directory. The run creates two disposable tables and two readers. The native leg fetches PDF URLs directly. The control uses PDFium at 144 DPI. The fixture dependencies are `pypdfium2==4.30.0` and `pillow==13.0.0`.

```sh
export ANTFLY_BOOTSTRAP_ADMIN_PASSWORD="$(openssl rand -hex 24)"
export ARCHIVE_ANTFLY_AUTH="admin:$ANTFLY_BOOTSTRAP_ADMIN_PASSWORD"
export ANTFLY_MODELS_DIR="${ANTFLY_MODELS_DIR:-$HOME/.antfly/inference/models}"
antfly inference pull hf:google/embeddinggemma-2:bf16-safetensors-bundle-v1 --models-dir "$ANTFLY_MODELS_DIR"
antfly inference pull hf:lightonai/LightOnOCR-3-0.8B:safetensors@36d8636925327c671bd8e479c517a004f7566bd9 --models-dir "$ANTFLY_MODELS_DIR"
state="$(mktemp -d)"
cat > "$state/config.json" <<'JSON'
{"public_inference":{"enabled":true},"remote_content":{"security":{"allowed_hosts":["127.0.0.1"],"block_private_ips":false}}}
JSON
antfly standalone --host 127.0.0.1 --port 38725 --auth true --health false \
  --config "$state/config.json" --models-dir "$ANTFLY_MODELS_DIR" \
  --data-dir "$state/db" --inference-scratch-budget-mb 6144 > "$state/server.log" 2>&1 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true' EXIT
curl --retry 30 --retry-connrefused --retry-delay 1 -fsS -u "$ARCHIVE_ANTFLY_AUTH" \
  http://127.0.0.1:38725/db/v1/tables > /dev/null
uv run --with pypdfium2==4.30.0 --with pillow==13.0.0 python pdf_vector_migration.py \
  --endpoint http://127.0.0.1:38725 --out "$state/qualification"
```

For corpus runs through `native_release.py`, use `--expected-version 0.3.3` to pin the subject. The runner writes the observed version and binary SHA-256 to `subject.json` in its state directory. The historical v0.3.1 cohorts can be replayed with `--expected-version 0.3.1`.

The client writes per-leg JSON receipts. A failed behavioral check gives a nonzero exit even if the database reports complete vector coverage. Fixture timings include model warm-up effects and use a single closed-loop reader. Use the archive campaign for matched latency comparisons.

For the full representation comparison, the admission condition is that a tenant-scoped query on each serving generation returns the expected physical page. Score dense retrieval first on the same 90 questions, filters, and 20-distinct-page budget, then score hybrid retrieval on B. Record rendered pages, OCR calls and reported tokens, chunks, vectors, storage, backfill time, query latency and cutover separately. Include application rendering, OCR and indexing costs for each engine. Keep the publisher-text encoder replacement as a separate experiment.

#### Matched representation fixture for all five engines

The shared-input PDF arm fetches and renders the same physical pages for each adapter. For passage generation, the application calls Antfly’s model-aware `/ai/v1/chunk` with the pinned EmbeddingGemma 2 identity, the `RETRIEVAL_DOCUMENT` task, a 160-token target, zero overlap and 768 dimensions. It follows every continuation and requires complete coverage. All five adapters use those boundaries and vectors. The native Antfly arm uses its configured extraction, chunk and index enrichments. Start a loopback inference endpoint with both model bundles to prepare the public fixture.

```sh
python evaluations/archive/pdf_vector_compare.py prepare --models "$MODEL_URL" --out "$INPUTS"
python evaluations/archive/qualify.py --pdf-inputs "$INPUTS/inputs.json" --out "$RESULTS"
```

Every adapter serves A while B is partially populated. The client applies the same ledger correction and tenant change to both generations, waits for both public and audit readers to reflect the change, then routes new reads to B. The gates check dense page retrieval on A and B, hybrid retrieval on B, replacement of the old lexical evidence and the physical page of the additional two-page PDF. Each receipt includes the shared-input SHA-256, access mechanism, individual checks, and actual probe count. The fixture measures retrieval and application-orchestrated migration over matched representations. The separate Antfly-native run measures sourcing those representations directly from PDF URLs.

#### Full OfficeQA representation campaign

Use the v0.3.3 binary for new runs. Start its loopback inference server with the qualified Gemma and LightOnOCR bundles and `--scratch-budget-mb 16384`. On Wolfspider the first 233 PDFs ran with a 6 GiB scratch budget. A later OCR request required 12.63 GiB. Preparation resumed with a 16 GiB budget, which the full native PDF trial also uses. The preparation and database stages run serially on the benchmark host. Paths for the prepared inputs, raw rankings and database state must point to private storage.

```sh
python evaluations/archive/pdf_archive_inputs.py --models "$MODEL_URL" --data "$OFFICEQA" \
  --workload "$WORKLOAD" --out "$INPUTS" --subject "$(shasum -a 256 "$ANTFLY_BIN" | cut -d' ' -f1)"
python evaluations/archive/pdf_archive_campaign.py --inputs "$INPUTS" --data "$OFFICEQA" \
  --workload "$WORKLOAD" --binary "$ANTFLY_BIN" --models-dir "$MODELS_DIR" \
  --out "$RESULTS" --state "$DB_STATE"
```

Preparation checks the frozen inventory, renders every physical page at 144 DPI, and checkpoints both representations per PDF. Generation A contains one 768-dimensional image vector per page. Generation B uses the same model to chunk and embed each physical page through `/ai/v1/chunk`, targeting 160 tokens per passage with zero overlap. Pages with fewer than 50 non-whitespace characters go to LightOnOCR at 150 DPI. The shared worker requests up to 8,192 output tokens on the first call. A response that truncates at that ceiling retains the available PDF text layer and records the physical page and failed attempt. Pages with no usable text remain in the image index and in the original judgment population. OCR token totals count only calls that returned usage. Rerunning the preparation command verifies completed checkpoints and resumes remaining PDFs. When resuming an older run, the worker freezes the already-committed prefix in `identity.json` as `legacy_ocr_pdfs`. Those PDFs used 4,096 tokens with one retry at 8,192. To reproduce that schedule from scratch, pass `--legacy-ocr-pdfs N` with the recorded prefix length. Each new PDF receipt records its token limits. The final manifest groups completed-PDF processing time, OCR wall time, pages and calls by token policy. Processing time excludes downtime and abandoned attempts.

The five shared-input trials measure database build and serving time using identical prepared vectors. Both generations start with the frozen tenant fields, and Antfly uses `sync_level=write` with an explicit searchable-coverage check. Each trial verifies the distinct expected row counts of A and B, serves dense A queries during B construction, and switches the application route after B coverage and a scoped dense probe. The sixth trial supplies content-addressed PDF URLs directly to Antfly, measures managed indexing and switches the native alias. It uses the release's native text extraction, OCR fallback and 160-token chunker. The application OCR token policy applies only to shared-input preparation. The native trial reports the engine's own OCR outcomes. Tenant-visible source copies and native extraction counts are reported separately. Correction and revocation are exercised on the authored fixture.

The campaign records original-question citation recall@20, tenant-filtered recall, eligible results, build and cutover time, live traffic, and final database directory size. A is scored on dense retrieval. B is scored on dense, lexical and hybrid retrieval. Each channel gets 100 candidates. A failed subject writes an attempt receipt and independent subjects continue. Keep the host-native and VM deployment boundaries with any reported latency. The live query schedules differ between the matched open-loop runs and the native closed-loop alias diagnostic.

#### Publisher replay and measured raw-PDF sample

Use the pinned private V2 dataset, frozen workload, Antfly v0.3.3 binary and model bundles described above. Keep all generated catalogs, PDF hashes, rendered images, rankings and database directories on private storage. The public fixture uses synthetic documents.

Use a fresh run directory and raster catalog for v0.3.3. Checkpoints identify the binary and chunk policy. The earlier publisher-text encoder experiment used whitespace chunks; its receipts retain that definition. The Darwin arm64 v0.3.3 archive SHA-256 is `bd2c8291b287f57a3737502f12caaa21a4e57a761f44472e37654062409f5740`, and its extracted `antfly` binary SHA-256 is `29c39c36b6449512084b10cbd41ad606a579041053062ba95d01fff20377ce16`. Verify the archive against `antfly_zig_checksums.txt` and check `antfly version` before use.

Build the auxiliary raster fingerprint tool from a clean checkout of the Antfly v0.3.3 source with its matching Zig toolchain. It uses the release’s PDF renderer to reproduce the PNG bytes supplied to a remote image reader. The database under test is the released executable.

```sh
git clone --depth 1 --branch v0.3.3 https://github.com/antflydb/antfly.git "$BUILD/antfly"
cp evaluations/archive/pdf_render_hashes.zig "$BUILD/antfly/zig/lib/pdf/src/pdf_bench.zig"
(cd "$BUILD/antfly/zig" && zig build lib-pdf-bench)
RENDERER="$BUILD/pdf-render-hashes"
install -m 755 "$BUILD/antfly/zig/zig-out/bin/lib-pdf-bench" "$RENDERER"
EVAL=evaluations/archive
python "$EVAL/publisher_replay.py" build --data "$OFFICEQA" --catalog "$CATALOG" --renderer "$RENDERER"
python "$EVAL/officeqa_sample.py" --data "$OFFICEQA" --workload "$WORKLOAD" --out "$PRIVATE/sample-workload"
```

The catalog checks the upstream acquisition and indexes every PDF version and physical page, including missing publisher text. Omitting `--renderer` builds the text lookup first. Running the command again with the renderer adds the native raster index. Native Antfly sends a rendered page through its configured OpenAI-compatible reader to a loopback replay server. A matching render resolves to the publisher text associated with the pinned source page. Identical rendered bytes with conflicting publisher values and unknown renders are errors. A known missing page returns empty text and is counted. The application first checks the embedded PDF text. On fallback it renders the page at 150 DPI and uploads the PNG to a loopback reader, which looks up the source version and physical page in the same catalog. The timed build includes rendering and request transport. These requests incur no OCR model inference. To qualify the release on scanned, missing-text and born-digital fixture pages, run `qualify_publisher_replay.py --endpoint "$ANTFLY_URL" --renderer "$RENDERER" --out "$PRIVATE/check"` with the standalone and admin environment from the PDF fixture above.

Run each cohort on an exclusive benchmark host. The native trial needs only the verified source inventory, query vectors and PDF URLs. It can start before the application prepares reference vectors. The matched trials build both generations by fetching the original source objects and computing vectors inside the timed phases. All five engines use the same application pipeline, version-checked HTTP objects, tenant overlays and probe budget. The shared preparation step produces independent coverage counts and cost receipts. Report its elapsed time separately. Native Antfly uses its own chunker and managed alias.

```sh
run_study() {
  python "$EVAL/document_study.py" "$@" --data "$OFFICEQA" --catalog "$CATALOG" \
    --workload "$WORKLOAD" --binary "$ANTFLY_BIN" --models-dir "$MODELS_DIR"
}
for stage in native prepare matched; do
  run_study "$stage" --sample-workload "$PRIVATE/sample-workload" --out "$PRIVATE/sample" --state "$DB_STATE/sample"
done
for stage in prepare matched native; do
  run_study "$stage" --out "$PRIVATE/full" --state "$DB_STATE/full"
done
```

Use `--engines antfly lance` and `--engines postgres opensearch vespa` on successive matched invocations to control VM lifetime. The sample uses an 8,192-output-token ceiling and real LightOnOCR. Its public and scoped excerpt probes test physical-page retrieval on the small corpus. Full replay uses the original question and citation population. The sample writes `cost-estimate.json` after preparation. It gives observed per-document wall time, OCR calls and reported token coverage, and estimates serial shared-worker time by multiplying each stratum's measured seconds per page by its total pages. Replay timing, sample timing, and the estimated OCR service time are separate measurements.

Run `python "$EVAL/document_study_report.py" --root "$PRIVATE" --out "$PRIVATE/aggregate.json"` to collect finished trial receipts from `sample/` and `full/`. The report preserves pending or failed trials and distinguishes sample excerpt probes from the full original-question scores.

### Reusing embeddings after a source edit

Pass `--embedding-cache /path/on/private-volume/officeqa-vectors.sqlite` to `document_study.py prepare` and reuse that SQLite file for subsequent preparations. Use a fresh output directory for a changed acquisition or extraction recipe. The output is still the same per-PDF JSONL shard format that the database-only comparisons and batch sweeps read. Keep the cache alongside private benchmark data because the page plans contain passage text.

The cache keys each vector by the exact model input, modality, model and verified identity, runtime digest, task and output dimensions. It keys each page plan by extracted text and the model-aware chunking policy. On an edited page the worker asks the chunk endpoint for passage boundaries with execution disabled, then embeds only missing passage inputs. Images are keyed by the rendered PNG request. An unchanged image can be reused even when the extracted text changes. Each preparation makes one query inference to verify the model identity. Cache hits, computed inputs and plan counts are recorded in the new per-PDF receipts and in `last-cache-run.json`.

When resuming older preparation shards, the worker imports their verified passage vectors and preserves the frozen query vectors. Older image shards remain usable through their original PDF checkpoints. They omit the rendered PNG input digest, so image reuse across edited PDFs starts with images seen by the new cache. The timed native and application-managed end-to-end deployments continue to generate both representations from PDFs. The frozen-vector sweep reads the shard files directly.

To run the model-backed cache qualification, set `OFFICEQA_TEST_MODELS` to a local v0.3.3 inference endpoint with EmbeddingGemma 2 installed, then run `python -m unittest discover -s evaluations/archive`. On the authored seven-passage page, replay performed zero document embeddings. Editing one word reused six passages and computed one. The largest squared vector distance between the fresh fused and cached preparation paths on the original page was 2.19 × 10⁻¹².

Preparation and application-managed PDF trials start the loopback inference service with a 64 MiB encoded HTTP body limit and save the setting in `model-transport.json`. A 144-DPI OfficeQA page produced a 15,058,113-byte PNG and a 20,077,698-byte JSON embedding request. On Wolfspider the v0.3.3 benchmark binary accepted that exact request at the 64 MiB limit and returned a finite 768-dimensional vector under the expected model identity.

During offline preparation, the worker checks the PDF text layer first. Pages with fewer than 50 non-whitespace characters take their fallback text directly from the verified publisher catalog, keyed by PDF digest and one-based physical page. This avoids the second raster render, PNG encoding and HTTP upload. The visual index still embeds the original 144-DPI page image. Timed application-managed builds still render the fallback page at 150 DPI and submit it to the replay endpoint. Earlier preparation receipts used this HTTP path as well. The preparation manifest groups wall time by transport, and new per-PDF receipts record direct lookups.

On Wolfspider, both fallback paths returned identical text and extraction labels for 23 OfficeQA pages from 13 PDFs, including one page with missing publisher text. Alternating the order of the two paths on the same pages, text selection and fallback took 1.111 s in total via HTTP and 0.011 s via direct lookup. The mean saving was 48 ms per fallback page. This measurement covers text selection and fallback only.

Additional inference endpoints can assist offline preparation. On the corpus host, run `pdf_archive_inputs.py` with the primary worker's data, workload, source references, replay catalog and release digest. Set `--models` to a loopback SSH forward to the second endpoint, `--assist-inputs` to the primary inputs directory, and `--out` to a separate staging directory on the same volume. Give each helper its own output directory, `--embedding-cache` and `--assist-name`. Per-PDF locks on the corpus host assign disjoint work, and shared staging lets another helper recover an interrupted publication. The helper verifies the frozen representation identity, processes the largest remaining PDFs first, and publishes both checked shards before each receipt. Only the primary finalizes the manifest. Helper receipts record the worker label in `preparation_worker`. The timed database trials run on the primary host.

### Full database comparison with prepared embeddings

Reuse the completed input manifest, per-PDF shards and query vectors on the benchmark host. The following command runs the shared-vector migration and serving trials. The partitioned PostgreSQL passage control is described below.

```sh
python "$EVAL/pdf_archive_campaign.py" --frozen-vectors \
  --engines antfly lance opensearch vespa --inputs "$INPUTS" --data "$OFFICEQA" \
  --workload "$WORKLOAD" --binary "$ANTFLY_BIN" --models-dir "$MODELS_DIR" \
  --out "$PRIVATE/frozen-vector-results" --state "$DB_STATE"
```

To repeat the full Antfly and PostgreSQL database comparison on a newer Antfly release, use a fresh results directory and database volume. Supply the executable that originally prepared the corpus so the runner can check its digest against the frozen manifest.

```sh
python "$EVAL/pdf_archive_campaign.py" --frozen-vectors --engines antfly postgres \
  --inputs "$INPUTS" --data "$OFFICEQA" --workload "$WORKLOAD" \
  --binary "$RC5_BIN" --runtime-version 0.3.8-rc.5 \
  --preparation-binary "$V033_BIN" --models-dir "$MODELS_DIR" \
  --out "$PRIVATE/rc5-pair-results" --state "$DB_STATE"
```

Traffic protocol `scheduled-a-reads-v3` schedules a read every half second at the default load. Candidate readiness closes the schedule at an exclusive slot index. The dispatcher accounts for each earlier slot and waits for submitted reads against A before switching to B. Receipts record actual dispatch time and latency from the scheduled arrival. On macOS the dispatcher uses a kqueue deadline timer to limit wakeup coalescing. The aggregate report includes arrival-to-dispatch and dispatch-to-completion p95 and counts reads dispatched at or after readiness separately. Pass `--profile-latency` to repeat the median, p95 and p99 scoped queries against Antfly after scoring. The private `latency-profiles.jsonl` records paired ordinary and profiled calls for each retrieval channel. Saturation, missing observations and query errors still fail the trial. Use a fresh results directory when moving from v2 to v3.

New frozen-vector attempts journal completed baseline and migration requests (including errors and capacity drops) to private `baseline-reads.jsonl` and `migration-reads.jsonl`. The client appends elapsed seconds and cumulative acknowledged B rows to `b-acknowledgments.jsonl`. At cutover it publishes `cutover-measurements.json` before scoring B. Use its `scheduled_arrivals` as the exclusive migration slot bound when reading the raw journal. The final `result.json` also includes the ranking scores. An interrupted attempt can have partial journals; a cutover checkpoint alone does not certify a completed trial.

The [full-corpus evidence report](observations/officeqa-pdf-full.md) records the verified inputs, both cutovers, scheduled-read outcomes by scheduler version, and post-cutover retrieval scores.

The runner verifies the prepared shard checksums before loading either index. The Antfly adapter writes the vectors through an external embedding index. The trial includes batch submission, indexing, searchable coverage and application cutover. The native PDF fixture exercises pipeline configuration and native alias cutover separately. Acknowledged row counts appear in each attempt's `rankings/a-write-progress.json` and `rankings/b-write-progress.json`.

### PostgreSQL reader concurrency

Install the PostgreSQL client with the repository's pinned pool dependency (`psycopg[binary,pool]` in [the retrieval requirements](../retrieval/requirements.in)). The migration runner opens eight authenticated sessions per tenant and generation before reading that generation, matching the eight-worker limit. Each session sets HNSW strict iterative scan once. Scheduled reads record per-channel pool checkout and execute-through-fetch time under `postgres_seconds`. The existing `channel_seconds` still times the whole adapter call. Historic receipts used one persistent connection per tenant and include any time spent waiting for it.

To isolate that difference, run the following against a disposable pgvector database. The control uses one image index, the same tenant logins and frozen queries, and one or eight pre-opened sessions per tenant in opposite orders. Each arm serves paced reads and same-tenant bursts while writing the same passage batches. It checks row counts, page eligibility and identical ordered results.

```sh
python evaluations/archive/postgres_pool_replay.py --endpoint "$PG_DSN" \
  --corpus "$FROZEN_INPUTS" --workload "$WORKLOAD" --out "$PRIVATE_RUN/pool-replay.json"
```

### PostgreSQL passage serving with tenant partitions

This serving-only control uses the frozen passage shards and query embeddings. A list partition holds each tenant's rows. Readers log in with distinct PostgreSQL roles and query their own partition. Setup checks that each role can read its leaf and receives a permission error for the parent and every sibling. The partitioned indexes cover lexical search, cosine HNSW and the three JSONB filter fields. The runner uses the shared search, fusion and eligibility checks at depth 100 and scores the top 20 pages. It checkpoints every timed query and preserves the six ranking files for comparison. Setup time is outside the serving measurement.

Use a dedicated PostgreSQL database with the pinned pgvector image and an owner connection. Pass the password through libpq's environment or password file. Keep the database and output directory together for resume.

```sh
python "$EVAL/postgres_partition_serving.py" --endpoint "$PG_DSN" \
  --corpus "$PRIVATE/full/inputs" --workload "$WORKLOAD" --out "$PRIVATE/partition-serving"
python "$EVAL/original_recall.py" --data "$OFFICEQA" --result "$PRIVATE/partition-serving"
```

The earlier full-corpus shared-table RLS attempt inserted 290,936 image rows and 3,901,463 passage rows. Its post-cutover lexical replay was deferred. A tenant-role plan selected a parallel sequential scan for a representative query. The owner plan with an explicit tenant predicate used GIN. The RLS attempt has no complete post-cutover latency or quality result. The partition control measures a separate physical design and access policy.

## Matched OfficeQA release qualification

The publisher-text lifecycle and matched passage trials use the released Antfly
v0.3.12 image (source tag commit `d1030ad86dcd8e123a0b47d0f272fe0e9487c4db`).
Pin the multi-platform index below. The Linux ARM64 manifest is
`sha256:488de110c04bb27683f8eee1c6333eb4f1e127b2450b30c471053633b5a22aeb`.
The release pin applies to these new trials only. Historical receipts retain their
original versions.

```sh
RELEASE_DIGEST='ghcr.io/antflydb/antfly@sha256:3085d2deeb4ddab5963bd74a86e53eb3aa24996e480e1b79410cb5b241161302'
LAYOUT=partitioned
```

Use the locked PostgreSQL client versions in `../retrieval/requirements.lock` and a dedicated, idle Docker VM. Run the host client from this directory. Keep input data, raw receipts and logs on the approved private host. Use fresh output directories. The passage runner checks the pinned full-corpus fingerprint and hashes every input shard. The backing disk defaults to `/dev/vdb`. Set `--device` when the guest uses another disk.

```sh
for layout in shared partitioned; do
  python3 matched_passage_vm.py --corpus "$PDF_VECTORS" --workload "$WORKLOAD" \
    --engine postgres --pg-layout "$layout" --pilot --out "$OUT/pilot-$layout"
  python3 matched_passage_report.py "$OUT/pilot-$layout"
done
python3 matched_passage_vm.py --corpus "$PDF_VECTORS" --workload "$WORKLOAD" \
  --engine antfly --antfly-image "$RELEASE_DIGEST" --pilot --out "$OUT/pilot-antfly"
python3 matched_passage_report.py "$OUT/pilot-antfly"
```

Before full runs, freeze the PostgreSQL layout, verify the release digest and inspect the pilots for skipped reads, empty results, scope failures and restart failures. Compare both elapsed time through searchable coverage and read latency. Each fresh build includes creation, all committed batches, indexing, and a successful scoped probe. PostgreSQL builds its search indexes after COPY while Antfly indexes asynchronously. Time to last acknowledgement alone omits this difference.

```sh
python3 matched_passage_vm.py --corpus "$PDF_VECTORS" --workload "$WORKLOAD" \
  --pg-layout "$LAYOUT" --antfly-image "$RELEASE_DIGEST" --out "$OUT/full"
python3 matched_passage_report.py "$OUT/full"
```

### Dense search effort after cutover

See the [matched full-corpus dense comparison](observations/officeqa-dense-cutover.md) for first-pass and repeat measurements.

For a separate Antfly diagnostic, use a fresh output directory and add
`--engine antfly --postcutover-effort` to the full run. The runner first
records the usual migration, cutover, search and restart results with the
server default. It then repeats the 408 dense queries three times with the
same settings on the recovered database before sweeping effort. See
`rankings/effort/repeats.json` for page order agreement with the first
post-cutover pass, latency by filter and container I/O per repeat. A restart
does not clear the guest page cache. These are successive passes, not
independent cold starts.
Container lifetime resource counters include the extra work. Compare the
original latency receipt separately from this warm diagnostic.

For an isolated ordinal comparison, use the full matched runner with
`--engine antfly --antfly-dense-candidate --candidate-timing --ordinal-timing shipping`
and an immutable local image. Use a fresh output directory and
`--ordinal-timing expanded-fill` to change only the window density threshold
and admission on the first fill. The cache budgets, search effort and replay
settings stay at their shipping values. Both runs record process RSS,
cgroup residency, faults and device I/O between phases. A new counter series
starts at recovery. The first dense pass after ingestion is the primary
latency measurement.

Add `--ordinal-study` to either run for a separate comparison after recovery.
It reopens the disposable volume in both orders and checks each ordered
candidate and page against the first reader. All 408 responses must also
match the original top 20 pages and eligibility judgments. Each reader
executes two unprofiled passes, a 60-second idle interval, and a separate
profile pass. An ordinal p95 of at least 25 ms or cache coverage below 98%
on the first expanded-fill profile adds a three-position cursor comparison.
If some lookups also bypass aligned windows, it adds a prefix comparison.
Each extra arm changes one setting relative to expanded-fill. The study
keeps the guest page cache across reader processes. Its intervals resample
questions with their filter variants together and are conditional on the
observed runs. Keep individual timings and rankings private.

Alternatively, use `--idle-after-timing` with `--ordinal-timing shipping`.
After the shipping process stops, a separate process opens the same
disposable volume with maintenance tracing. It runs the 408 dense
queries before and after five minutes without client requests, followed
by an immediate repeat. Keep the worker trace on the private host. Use
the Antfly benchmark helper `passage_transition_io.maintenance_summary`
with `bounds` from `idle-after-timing.json`, prefixing each retained
JSON line in `worker-io.jsonl` with `maintenance_io `. Check the recorded
and rejected span counts before interpreting the totals. Its whole-worker intervals
use the guest clock. Threads can emit overlapping spans and their
charged bytes overlap device counters. Missing events cannot establish
that a worker incurred no I/O.

For post-ingestion memory attribution on a local Antfly candidate image,
use `--engine antfly --antfly-dense-candidate --memory-timeline --serving-memory`.
This requires the serving WAL gauges. It binds the health port to loopback,
samples replacement progress approximately once a minute and records
process, cgroup, WAL and cache counters between passes. The recovered
database runs three default-effort dense repeats. Add `--postcutover-effort`
only for an additional effort sweep. Keep all raw receipts on the trial host.
The matched report checks the phase order, WAL accounting and all 408 ordered
page lists per repeat. Its peak sample uses the counters observed together
at the highest sampled anonymous process RSS. Resource charges, allocations
and physical residency can overlap and must be compared separately.
The cumulative trim counter resets on process restart. After all timed
passes the runner extracts available HBC and posting counters from sampled
text batches into `batch-memory.json`. A missing series means no matching
records were retained. The last batch sample may precede cutover, and
per-field maxima can occur at different times.

The sweep groups all variants of a normalized question together. It orders
the groups by SHA-256 of the normalized question and uses the first fifth
for calibration. It tests the default and eight lower effort settings,
then freezes up to two alternatives before scoring the remaining groups.
One candidate prioritizes speed within half a percentage point of the
default's calibration recall. The other prioritizes recall below the
historical PostgreSQL p95 of 795.27 ms. If a constraint has no qualifying
point the runner tests the highest-recall or fastest alternative, respectively.

Read `rankings/effort/selection.json` and `rankings/effort/result.json`
on the private host. The held-out interval resamples question groups.
The full replay includes the calibration set and alternates the first
setting across queries. A second warm pass in `serial.json` runs each
setting separately in the original query order and checks page rankings
against the interleaved run. Validate any chosen setting on a fresh cutover
before drawing a performance conclusion against another engine.

`profiles.json` samples the median, p95, p99 and slowest default requests
in each filter group. `projection.json` repeats those probes with page
projection and IDs alone, alternates which goes first and requires identical
ordered IDs. These profiled requests are outside the timing runs. Container
counters include background activity. The difference between the two arms
estimates incremental projection cost and cannot attribute all primary-store
reads to projection. Keep the raw profiles on the benchmark machine.

Use `python3 dense_passage_groups.py --corpus "$CORPUS" --workload "$WORKLOAD" --rankings "$RANKINGS"`
on that host to compare the complete dense passes by eligible passage count.
This sums each eligible document's chunks once within the query tenant.
The denominator is the total row count across all tenant views. The tail
count includes queries at or above the overall p95 for that pass.

For a separate physical-layout comparison, add `--antfly-tenant-tables`
to a fresh Antfly run. Generation A stays shared. Generation B uses three
one-shard tables, one per benchmark tenant. The client batches 128 rows
per table, routes by tenant, and uses a table-specific API key with the
original row policy. All three tables must reach their own acknowledged
counts on both indexes. This changes tree construction and application
routing. Compare recall alongside latency and account for the extra tables.

For a separate read sample on an isolated Linux benchmark disk, an operator
with access to the guest's tracefs can run
`python3 passage_read_mix.py "$DISPOSABLE_VOLUME_ID" 30` inside the guest.
The script restricts its transient trace instance to reads on the backing
disk and classifies requests against stable extents of that Docker volume.
It prints aggregate counters. Compare issued reads to completions with
allowance for in-flight requests. Report the unmapped fraction and the
sample window. Keep this instrumentation outside the scored run.

The separate publisher-text refresh uses the original five-engine cohort, with no model calls. Use a Docker host with the repository, inputs and output mounted into the guest. The PostgreSQL adapter uses disjunctive English lexemes. Antfly uses scoped API keys. The scorer rejects mixed historical and refreshed cohorts.

```sh
python3 qualify.py --corpus "$PUBLISHER_VECTORS" --workload "$WORKLOAD" \
  --retrieval-only --antfly-image "$RELEASE_DIGEST" --out "$OUT/retrieval"
python3 compare_receipts.py --workload "$WORKLOAD" \
  --run antfly "$OUT/retrieval/antfly" --run postgres "$OUT/retrieval/postgres" \
  --run opensearch "$OUT/retrieval/opensearch" --run vespa "$OUT/retrieval/vespa" \
  --run lance "$OUT/retrieval/lance"
```

### Comparing performance receipts

The retrieval refresh times initial create/load/finish, schema evolution and population,
then the remaining indexed-count wait. Each adapter checks its own counts. These checks
do not prove every document is searchable. Each channel runs sequentially across the
same evolved variants. The private timing arrays include client work such as eligibility
checks, page projection and hybrid fusion. The public audit exports nearest-rank
p50/p95/p99/max and recall by channel. Embedded LanceDB and networked deployments
have different overheads. These timings do not measure concurrent throughput.

The matched passage report separates initial readiness, replacement write calls
(including retries), last acknowledgement, searchable coverage plus the positive probe,
and cutover. It reports the scheduled read distribution, drops and errors separately.
Device bytes and operations cover baseline through cutover. Peak cgroup memory covers
the container lifetime up to cutover.

Disk footprints use allocated KiB from du, converted to bytes. Measure before loading
and after retrieval, or after verified restart with both generations retained in the
passage trial. The roots include PostgreSQL cluster files and WAL, Antfly's data
directory, OpenSearch data, Vespa var and the LanceDB database respectively. This is
deployment footprint at that instant, not compacted index size. The matched guest
also samples filesystem usage every 15 seconds. Its peak growth can include unrelated
filesystem activity and miss short spikes. Missing measurements stay null. Never
substitute cumulative bytes written for retained size.

### Five-engine performance and recovery

Use an idle Docker host and a fresh output directory. Run the host Python client
with the pinned retrieval dependencies. A separate interpreter for LanceDB can
be selected with `--lance-python`. Keep the input and output directories private.

```sh
python3 qualify_lifecycle.py --engines postgres opensearch vespa lance antfly \
  --corpus "$PUBLISHER_VECTORS" --workload "$WORKLOAD" \
  --antfly-image "$RELEASE_DIGEST" --out "$OUT/lifecycle"
python3 compare_receipts.py --workload "$WORKLOAD" \
  --run postgres "$OUT/lifecycle/postgres" --run antfly "$OUT/lifecycle/antfly" \
  --run vespa "$OUT/lifecycle/vespa" --run lance "$OUT/lifecycle/lance" \
  --run opensearch "$OUT/lifecycle/opensearch"
```

1. Create A and load the same tenant-expanded publisher chunks. Time insert calls
   and report rows/s through index finish and count verification. The server adapters
   submit 128 rows per call to the adapter. Vespa sends one request per row.
   Embedded LanceDB adds 2,048 rows per call. Antfly uses full_index here and
   write for the separate passage migration. Batch percentiles describe these
   adapter settings and do not imply equivalent durability barriers.
2. Schedule hybrid reads using the initial filters at two arrivals per second
   with eight slots while evolving the schema and populating retention metadata.
   Each query checks candidate eligibility. Count drops, errors and empty results.
   Completed reads per second include drain time. This is a fixed offered load.
   Different update durations expose different numbers of repeated queries.
3. After count verification, drain concurrent reads and replay the evolved filters
   sequentially. Report recall and latency by channel separately from live traffic.
4. Restart the disposable server or reopen LanceDB in a fresh interpreter. Compare
   counts and ordered dense page IDs for the first evolved query per tenant.
   Verification time starts after shutdown and includes client reconnection.
   Record SIGTERM exit 143 separately for OpenSearch and Vespa. This checks
   planned restart behavior only. A failed server trial retains its container.

The resource windows cover initial creation through indexed count, evolution
through concurrent drain, and sequential retrieval. Linux server metrics sum
cgroup v2 I/O counters and measure CPU seconds and lifetime peak memory.
Embedded metrics include the client process, its peak RSS and OS-accounted
disk bytes. Per-operation counts are unavailable for the embedded process.
Cache hits, deferred writeback and storage layers affect these counters.
Initial write amplification divides accounted write bytes by logical input
bytes (compact UTF-8 JSON metadata including identity and body, plus four
bytes per vector coordinate). It excludes later background writes. Peak disk
growth samples the underlying filesystem, including other activity, every
15 seconds. Allocated bytes per row use the whole data directory after restart.
Neither footprint implies a fully compacted index. The audit rejects mixing
lifecycle trials with the earlier sequential-only refresh.
