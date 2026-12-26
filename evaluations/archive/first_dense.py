"""Summarize the original dense pass without replaying queries or copying debug hits."""

import json
import math

STAGES = (
    "total",
    "db_access_wait",
    "constraint",
    "constraint_docs",
    "constraint_ordinals",
    "constraint_keys",
    "hbc_search",
    "hbc_index_search",
    "hbc_setup",
    "hbc_root_load",
    "hbc_runtime_txn",
    "hbc_scan_admission_wait",
    "hbc_rerank_admission_wait",
    "hbc_native_leaf_lookup",
    "hbc_projection_completion",
    "hbc_scratch_acquire",
    "hbc_node_cache_lookup",
    "hbc_quantized_cache_lookup",
    "hbc_child_expand",
    "hbc_filter_metadata_batch",
    "hbc_fallback_leaf_score",
    "hbc_subgroup_routing",
    "hbc_rerank_external_score",
    "hbc_rerank_vector_load",
    "hbc_admission_wait",
    "hbc_scan_bandwidth_queue",
    "hbc_leaf_score",
    "hbc_rerank",
    "hbc_rerank_metadata_lookup",
    "hbc_rerank_artifact_read",
    "doc_key_resolve",
    "doc_ordinal_lookup",
    "load_projected_document",
    "postprocess",
)
COUNTS = (
    "ordinal_lookups",
    "ordinal_range_lookups",
    "ordinal_cache_hits",
    "ordinal_window_lookups",
    "ordinal_partial_hits",
    "hbc_nodes_visited",
    "hbc_leaf_scan_bytes",
    "hbc_native_leaf_scan_hits",
    "hbc_native_directory_reuses",
    "hbc_native_leaf_scan_fallbacks",
    "hbc_native_adjacent_leaf_hints",
    "hbc_native_adjacent_leaf_hint_bytes",
    "hbc_admission_selected_scan_bytes",
    "hbc_filter_candidates",
    "hbc_filter_rejected",
    "hbc_rerank_vector_physical_reads",
    "hbc_rerank_vector_physical_bytes",
    "hbc_leaves_explored",
    "hbc_approx_vectors_scored",
    "hbc_rerank_candidate_count",
    "hbc_rerank_artifact_vectors_loaded",
    "hbc_rerank_read_mapped_bytes",
)
FIELDS = tuple(k + "_ns" for k in STAGES) + COUNTS


def capture(response):
    """Allowlist numeric values only. Absent counters are not zero."""
    profile = response.get("profile", {}).get("dense_search") or {}
    result = {k: profile[k] for k in FIELDS if k in profile and profile[k] is not None}
    if any(type(n) is not int or n < 0 for n in result.values()):
        raise ValueError("invalid first-pass counter")
    if result.get("ordinal_cache_hits", 0) > result.get("ordinal_lookups", 0):
        raise ValueError("ordinal hits exceed lookups")
    if result.get("ordinal_range_lookups", 0) + result.get(
        "ordinal_cache_hits", 0
    ) > result.get("ordinal_lookups", 0):
        raise ValueError("ordinal range positions exceed lookups")
    return result


def cohort(rows):
    def distribution(values):
        ordered = sorted(values)
        return dict(
            n=len(values),
            p50=ordered[math.ceil(len(values) * 0.5) - 1],
            p95=ordered[math.ceil(len(values) * 0.95) - 1],
            mean=sum(values) / len(values),
        )

    report = {"requests": len(rows)}
    for key in FIELDS:
        durations = key.endswith("_ns")
        values = [
            row[key] / 1e6 if durations else row[key] for row in rows if key in row
        ]
        if values:
            report[key[:-3] + "_ms" if durations else key] = distribution(values)
    if "ordinal_lookups" in report and "ordinal_cache_hits" in report:
        both = [r for r in rows if "ordinal_lookups" in r and "ordinal_cache_hits" in r]
        n = sum(r["ordinal_lookups"] for r in both)
        if n:
            report["mapping_hit_fraction"] = (
                sum(r["ordinal_cache_hits"] for r in both) / n
            )
            report["mapping_samples"] = len(both)
    return report


def mapping_latency(rows, times, target_ms=795):
    """Measure actual wall latency by fraction of requested mappings served.

    Keep rows with missing counters or zero lookups separate from cache misses.
    A filter can have many more ordinals than another. Classify requests first
    and count each once, independent of their weight in mapping_hit_fraction.
    """
    buckets = {
        k: [] for k in ("under_02", "02_to_50", "50_to_98", "98_to_100", "unmeasured")
    }
    for row, seconds in zip(rows, times, strict=True):
        n = row.get("ordinal_lookups")
        hits = row.get("ordinal_cache_hits")
        if not n or hits is None:
            label = "unmeasured"
        elif 100 * hits < 2 * n:
            label = "under_02"
        elif hits * 2 < n:
            label = "02_to_50"
        elif 100 * hits < 98 * n:
            label = "50_to_98"
        else:
            label = "98_to_100"
        buckets[label].append(round(seconds * 1e9))
    return {
        "target_ms": target_ms,
        "by_hit_percent": {
            key: {
                "requests": len(sample),
                "at_or_above_target": sum(t >= target_ms * 1000000 for t in sample),
                "p95_ms": sorted(sample)[math.ceil(len(sample) * 0.95) - 1] / 1e6,
            }
            for key, sample in buckets.items()
            if sample
        },
    }


def residual_latency(rows, times, target_ms=795):
    """Optimistic arithmetic only. Keep each request's other elapsed time fixed.

    A stage can include nested work or overlap other stages. Subtract exactly
    one stage at a time, never add savings. Omit incomplete counters rather
    than comparing different subsets of the scheduled requests.
    """
    wall_ns = [round(t * 1e9) for t in times]

    def stats(sample):
        return {
            "p95_ms": sorted(sample)[math.ceil(len(sample) * 0.95) - 1] / 1e6,
            "at_or_above_target": sum(n >= target_ms * 1000000 for n in sample),
        }

    model = {}
    for name in STAGES:
        key = name + "_ns"
        if not all(key in row for row in rows):
            continue
        residual = [wall - row[key] for wall, row in zip(wall_ns, rows, strict=True)]
        model[name] = dict(
            stats([max(0, n) for n in residual]),
            exceeding_wall_count=sum(n < 0 for n in residual),
        )
    return dict(target_ms=target_ms, observed=stats(wall_ns), without_stage=model)


def summarize(rankings):
    rows = json.loads((rankings / "first-dense-profile.json").read_text())
    times = json.loads(
        (rankings / "b-after-schema-change-dense-seconds.json").read_text()
    )
    if (
        not isinstance(rows, list)
        or len(rows) != 408
        or not isinstance(times, list)
        or len(times) != len(rows)
    ):
        raise ValueError("expected all 408 first-pass measurements")
    if any(
        type(t) not in (int, float) or not math.isfinite(t) or t <= 0 for t in times
    ):
        raise ValueError("invalid dense timings")
    if any(
        not isinstance(r, dict) or r != capture({"profile": {"dense_search": r}})
        for r in rows
    ):
        raise ValueError("unknown or invalid first-pass fields")
    ordered = sorted(range(len(rows)), key=times.__getitem__)
    tail = ordered[math.ceil(len(rows) * 0.95) - 1 :]
    return dict(
        profiled_requests=sum(bool(r) for r in rows),
        residual_latency=residual_latency(rows, times),
        mapping_latency=mapping_latency(rows, times),
        all_requests=cohort(rows),
        slowest=cohort([rows[i] for i in tail]),
        first_quarter=cohort(rows[:102]),
        last_quarter=cohort(rows[-102:]),
    )
