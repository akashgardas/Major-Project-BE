"""Rebuild Phase 9E artifacts from frozen, local trial records."""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from statistics import median

from .publication_figures import write_figures
from .reporting import summarize as summarize_offline
from .run_live import summarize as summarize_live

ROOT = Path(__file__).resolve().parent
SOURCES = {
    "offline": "phase9c_results/trials.json",
    "offline_summary": "phase9c_results/metrics.json",
    "initial_live": "phase9d_live/first_run_partial.json",
    "latest_live": "phase9d_live/run_20261216_214503.json",
    "live_fixtures": "live_cases.json",
}
PROVIDERS = ("gemini", "groq")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def consolidate():
    contents = {key: (ROOT / name).read_bytes() for key, name in SOURCES.items()}
    sources = {
        key: {"path": name, "sha256": hashlib.sha256(contents[key]).hexdigest()}
        for key, name in SOURCES.items()
    }
    offline = json.loads(contents["offline"])
    offline_metrics = list(summarize_offline(offline["trials"]))
    require(offline_metrics == json.loads(contents["offline_summary"]), "Offline metrics differ from the archived summary")
    require(len(offline["trials"]) == 2902, "Unexpected offline trial count")
    require(offline["metadata"]["live_provider_requests"] == 0, "Offline archive contains live requests")

    first = json.loads(contents["initial_live"])
    latest = json.loads(contents["latest_live"])
    require(first["mode"] == latest["mode"] == "live", "Unexpected live archive mode")
    require(latest["dataset_sha256"] == sources["live_fixtures"]["sha256"], "Latest run fixture hash mismatch")
    rows = latest["trials"]
    pairs_summary = summarize_live(rows)
    require(pairs_summary == latest["summary"], "Latest live aggregates differ from archived report")
    counts = Counter(row["outcome"] for row in rows)
    sent = sum(row["outbound_requests"] for row in rows)
    require(sent == latest["provider_requests"] == counts["successful"] + counts["failed"] <= latest["request_budget"],
            "Unexpected live request accounting")
    paired_rows = {
        case: {r["provider"]: r for r in rows if r["case"] == case and r["outcome"] == "successful"}
        for case in pairs_summary["paired_cases"]
    }
    paired = []
    for case, providers in paired_rows.items():
        require(set(providers) == set(PROVIDERS), "Live case lacks a complete pair")
        require(len({r["task"] for r in providers.values()}) == 1, "Live pair task mismatch")
        paired.append({
            "case": case, "task": providers["gemini"]["task"],
            **{provider: {
                "latency_ms": r["latency_ms"], "total_tokens": (r["usage"] or {}).get("total_tokens"),
                "structural_valid": r["structural_valid"], "reference_match": r["reference_match"],
            } for provider, r in providers.items()},
        })
    paired_differences = [
        row["gemini"]["latency_ms"] - row["groq"]["latency_ms"] for row in paired
    ]
    return {
        "schema_version": 1, "sources": sources,
        "offline": {
            "phase": "9C", "trial_count": len(offline["trials"]), "metadata": offline["metadata"],
            "evidence": {
                "provider_processing": "local execution with mocked provider transports and synthetic token payloads",
                "fallback": "mocked provider faults and recoveries",
                "performance_routing": "local routing with synthetic histories and holdout outcomes",
                "retrieval": "local MiniLM/FAISS and BM25/RRF on a labeled synthetic corpus",
                "roadmap_generation": "production validator and service with scripted outputs",
                "workflow": "real FastAPI routes and disposable SQLite with mocked inference",
            },
            "metrics": offline_metrics,
        },
        "live_runs": {
            "initial": first,
            "latest": {
                "phase": latest["phase"], "started_utc": latest["started_utc"],
                "models": latest["models"], "request_budget": latest["request_budget"],
                "stop_reason": latest["stop_reason"], "outbound_requests": sent,
                "outcomes": dict(counts), "summary": pairs_summary, "paired_cases": paired,
                "median_paired_latency_delta_gemini_minus_groq_ms": median(paired_differences),
                "failures": [{k: r.get(k) for k in ("case", "provider", "http_status", "error", "latency_ms", "usage")}
                             for r in rows if r["outcome"] == "failed"],
            },
        },
        "cross_run_overlap": {
            "basis": "Initial report task labels aligned to the documented fixed trial order",
            "repeated_successful_pair": "explain-fractions",
            "also_repeated": ["mcq-area"],
            "pooled_comparison": False,
        },
    }


def ratio(entry):
    return f'{entry["count"]}/{entry["n"]}'


def table(headers, rows):
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows),
    ])


def tables(data):
    offline = {(r["experiment"], r["provider"], r["arm"]): r for r in data["offline"]["metrics"]}

    def arm(experiment, name):
        return offline[experiment, None, name]

    provider_rows = []
    for provider in PROVIDERS:
        direct = offline["provider_processing", provider, "direct"]
        mediated = offline["provider_processing", provider, "rosetta"]
        provider_rows.append([
            provider.title(), mediated["trial_count"], ratio(direct["fidelity"]), ratio(mediated["fidelity"]),
            f'{direct["latency_ms"]["median"]:.4f}', f'{mediated["latency_ms"]["median"]:.4f}',
            f'{mediated["paired_overhead_latency_ms"]["median"]:.4f}',
            f'{mediated["paired_overhead_latency_ms"]["p95"]:.4f}',
        ])

    comparisons = []
    for label, group, baseline, variant, field in (
        ("Task routing correctness", "task_routing", "fixed", "task_based", "correctness"),
        ("Invalid-response detection", "evaluator", "disabled", "enabled", "detection"),
        ("False acceptance", "evaluator", "disabled", "enabled", "false_acceptance"),
        ("False rejection", "evaluator", "disabled", "enabled", "false_rejection"),
        ("Validity among accepted structured responses", "evaluator", "disabled", "enabled", "accepted_structured_validity"),
        ("Recovery among simulated primary failures", "fallback", "disabled", "enabled", "recovery"),
        ("Recovery among eligible simulated failures", "fallback", "disabled", "enabled", "recoverable_only"),
        ("Performance routing correctness", "performance_routing", "fixed", "performance_aware", "correctness"),
        ("Simulated holdout success", "performance_routing", "fixed", "performance_aware", "simulated_holdout_success"),
    ):
        comparisons.append([label, f"{baseline} → {variant}", ratio(arm(group, baseline)[field]), ratio(arm(group, variant)[field])])
    retrieval = [[name.title(), r["trial_count"], f'{r["precision"]:.4f}', f'{r["recall"]:.4f}']
                 for name in ("semantic", "hybrid") for r in (arm("retrieval", name),)]
    workflow = arm("workflow", "planner")
    roadmaps = [
        ["Graph labels correctly classified", ratio(arm("roadmap_validation", "validator")["correctness"])],
        ["Scripted corrective graphs accepted", ratio(arm("roadmap_generation", "corrective_generation")["structural_validity"])],
        ["Planner outcomes matching expected kind and status", ratio(workflow["correct_outcome"])],
        ["Planner cases completed among those expected to complete", ratio(workflow["expected_completion"])],
        ["Planner cases completed overall", ratio(workflow["completion"])],
    ]
    first, latest = (data["live_runs"][name] for name in ("initial", "latest"))
    initial_rows = [[r["request"], r["provider"].title(), r["task"], r.get("http_status", r["outcome"]),
                     f'{r["latency_ms"]:.2f}' if r["latency_ms"] is not None else "—",
                     r["total_tokens"] if r["total_tokens"] is not None else "—"] for r in first["trials"]]
    live_summary = []
    for provider, result in latest["summary"]["providers"].items():
        paired = result["paired"]
        outcomes = result["outcomes"]
        live_summary.append([
            provider.title(), outcomes["successful"], outcomes["failed"], outcomes["skipped"], paired["responses"],
            f'{paired["median_latency_ms"]:.4f}', result["paired_median_total_tokens"],
            f'{paired["structurally_valid"]}/{paired["responses"]}',
            f'{paired["reference_matches"]}/{paired["reference_samples"]}',
        ])
    live_pairs = [
        [r["case"], *(f'{r[p]["latency_ms"]:.4f}' for p in PROVIDERS), *(r[p]["total_tokens"] for p in PROVIDERS)]
        for r in latest["paired_cases"]
    ]
    sections = [
        "# Consolidated experimental tables",
        "## Phase 9C offline and mocked evaluation",
        "### Native versus Rosetta processing with mocked provider responses",
        table(["Adapter", "Trials per path", "Direct fidelity", "Rosetta fidelity", "Direct median (ms)",
               "Rosetta median (ms)", "Paired overhead median (ms)", "Paired overhead p95 (ms)"], provider_rows),
        "### Routing, evaluation and fallback",
        table(["Endpoint", "Comparison", "Baseline", "Variant"], comparisons),
        "### Local labeled retrieval",
        table(["Method", "Queries", "Macro precision@2", "Macro recall@2"], retrieval),
        "### Graph validation and SQLite planner workflows",
        table(["Endpoint", "Observed"], roadmaps),
        "## Phase 9D first live run, operator-reported partial record",
        table(["Order", "Provider", "Task", "Outcome or HTTP status", "Latency (ms)", "Reported total tokens"], initial_rows),
        "Only the explanation was a complete pair. The Groq MCQ was an individual observation.",
        "## Phase 9D.1 latest live run",
        f'The run sent {latest["outbound_requests"]} requests and stopped after one Groq HTTP 400. '
        "Latency and token medians use only the five complete pairs.",
        table(["Provider", "Successful", "Failed", "Skipped", "Pairs", "Median latency (ms)", "Median reported tokens",
               "Structurally valid", "Reference matches"], live_summary),
        table(["Matched case", "Gemini latency (ms)", "Groq latency (ms)", "Gemini reported tokens", "Groq reported tokens"], live_pairs),
        "The first run and latest run were analyzed separately. The fractions explanation is a repeated matched case. "
        "The area MCQ was also attempted in both runs and paired successfully only in the latest run.",
    ]
    return "\n\n".join(sections) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "phase9e_results")
    args = parser.parse_args()
    output = args.output
    inputs = {ROOT / pathway for pathway in SOURCES.values()}
    require(all(output.resolve() != source.parent for source in inputs), "Choose a separate output directory")
    data = consolidate()
    output.mkdir(parents=True, exist_ok=True)
    (output / "metrics.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (output / "tables.md").write_text(tables(data), encoding="utf-8")
    write_figures(output, data)
    print(f"Wrote consolidated tables, metrics and figures to {output}")


if __name__ == "__main__":
    main()
