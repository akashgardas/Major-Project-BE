"""Aggregate recorded trials and render standalone comparison tables and SVGs."""
import json
from collections import defaultdict
from html import escape
from math import ceil
from statistics import mean, median


def fraction(numerator, denominator):
    return {"count": numerator, "n": denominator, "value": numerator / denominator if denominator else None}


def rate(rows, field):
    return fraction(sum(bool(row[field]) for row in rows), len(rows))


def timing(values):
    ordered = sorted(values)
    return {"median": median(ordered), "p95": ordered[ceil(0.95 * len(ordered)) - 1], "n": len(ordered)}


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        key = (row["experiment"], row.get("provider"), row["arm"])
        groups[key].append(row)
    for (experiment, provider, arm), items in groups.items():
        metrics = {"trial_count": len(items), "latency_ms": timing([row["latency_ms"] for row in items])}
        if experiment == "provider_processing":
            fields = [check for row in items for check in row["checks"].values()]
            metrics.update(fidelity=fraction(sum(fields), len(fields)), compatible=rate(items, "compatible"))
            for field in ("request_ms", "normalization_ms"):
                metrics[field] = timing([row[field] for row in items])
            if arm == "rosetta":
                baseline = {(r["case"], r["repetition"]): r for r in groups[(experiment, provider, "direct")]}
                for field in ("latency_ms", "request_ms", "normalization_ms"):
                    metrics["paired_overhead_" + field] = timing([
                        r[field] - baseline[(r["case"], r["repetition"])][field] for r in items
                    ])
        elif experiment == "evaluator":
            valid = [r for r in items if r["label_valid"]]
            invalid = [r for r in items if not r["label_valid"]]
            structured = [r for r in items if r["structured"] and r["accepted"]]
            metrics.update(
                detection=fraction(sum(not r["accepted"] for r in invalid), len(invalid)),
                false_acceptance=rate(invalid, "accepted"),
                false_rejection=fraction(sum(not r["accepted"] for r in valid), len(valid)),
                accepted_structured_validity=rate(structured, "label_valid"),
            )
        elif experiment == "fallback":
            metrics.update(
                completion=rate(items, "completed"),
                recovery=rate([r for r in items if r["primary_failed"]], "recovered"),
                recoverable_only=rate([r for r in items if r["recoverable"]], "recovered"),
            )
        elif experiment in {"task_routing", "performance_routing"}:
            metrics["correctness"] = rate(items, "correct")
            if experiment == "performance_routing":
                metrics["simulated_holdout_success"] = rate(items, "holdout_success")
                metrics["simulated_mean_latency_ms"] = mean(r["simulated_latency_ms"] for r in items)
        elif experiment == "retrieval":
            for field in ("precision", "recall"):
                metrics[field] = mean(r[field] for r in items)
        elif experiment == "roadmap_validation":
            metrics.update(
                correctness=rate(items, "correct"),
                valid_acceptance=rate([r for r in items if r["label_valid"]], "accepted"),
                invalid_detection=rate([r for r in items if not r["label_valid"]], "correct"),
            )
        elif experiment == "roadmap_generation":
            metrics.update(structural_validity=rate(items, "structurally_valid"), context=rate(items, "context_forwarded"))
        elif experiment == "workflow":
            metrics.update(
                completion=rate(items, "completed"),
                expected_completion=rate([r for r in items if r["completion_expected"]], "completed"),
                correct_outcome=rate(items, "correct"),
            )
        yield {"experiment": experiment, "provider": provider, "arm": arm, **metrics}


def display(value):
    if isinstance(value, dict) and "median" in value:
        return f'{value["median"]:.4f} / {value["p95"]:.4f}'
    if isinstance(value, dict):
        rate_value = value["value"]
        return f'{value["count"]}/{value["n"]} ({rate_value:.1%})' if rate_value is not None else "Undefined"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def bar_chart(path, title, axis, series, maximum, units=""):
    width = 770
    height = 100 + len(series) * 37
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" role="img">',
        f"<title>{escape(title)}</title>", '<rect width="100%" height="100%" fill="#fff"/>',
        '<g font-family="Arial, sans-serif" fill="#172d48">',
        f'<text x="24" y="30" font-size="20" font-weight="bold">{escape(title)}</text>',
        f'<text x="24" y="55" font-size="13">{escape(axis)}</text>',
    ]
    for index, (label, value) in enumerate(series):
        y = 72 + index * 37
        scaled = 320 * abs(value) / maximum if maximum else 0
        origin = 332
        svg.extend([
            f'<text x="24" y="{y + 17}" font-size="14">{escape(label)}</text>',
            f'<rect x="{origin if value >= 0 else origin - scaled}" y="{y}" width="{scaled}" height="24" fill="#256f81"/>',
            f'<text x="{origin + (scaled if value >= 0 else 0) + 8}" y="{y + 17}" font-size="14">{value:.2f}{units}</text>',
        ])
    path.write_text("\n".join(svg + ["</g></svg>"]) + "\n", encoding="utf-8")


def write_report(path, rows, metadata):
    summary = list(summarize(rows))
    (path / "metrics.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# Phase 9C measured offline results", "",
        f'Python {metadata["python"]}. {len(rows)} recorded trial rows. Zero live provider requests.', "",
        "Wall time is median / nearest-rank p95 in milliseconds. Each table reports its own sample sizes.", "",
    ]
    by_experiment = defaultdict(list)
    for row in summary:
        by_experiment[row["experiment"]].append(row)
    for experiment, items in by_experiment.items():
        fields = list(dict.fromkeys(k for row in items for k in row if k not in {"experiment", "provider", "arm"}))
        lines.extend([
            f'## {experiment.replace("_", " ").title()}', "",
            "| Arm | " + " | ".join(field.replace("_", " ") for field in fields) + " |",
            "| " + " | ".join("---" for _ in range(len(fields) + 1)) + " |",
        ])
        for row in items:
            label = " ".join(value for value in (row["provider"], row["arm"]) if value)
            lines.append("| " + " | ".join([label, *(display(row.get(k, "—")) for k in fields)]) + " |")
        lines.append("")
    lines.extend([
        "Provider token fields are synthetic payload values. Each successful paired trial records the fixture's "
        "36 prompt, 24 completion, 60 total and 3 reasoning tokens. Live token consumption was unmeasured.", "",
    ])
    (path / "tables.md").write_text("\n".join(lines), encoding="utf-8")
    stages = [
        (f'{row["provider"].title()} {label}', row[field]["median"])
        for row in by_experiment["provider_processing"] if row["arm"] == "rosetta"
        for label, field in (("request", "paired_overhead_request_ms"),
                             ("normalization", "paired_overhead_normalization_ms"),
                             ("total", "paired_overhead_latency_ms"))
    ]
    bar_chart(path / "translation_overhead.svg", "Rosetta paired local overhead",
              "Median Rosetta minus direct processing time", stages, max(abs(value) for _, value in stages), " ms")
    retrieval = [
        (f'{row["arm"].title()} {metric}@2', 100 * row[metric])
        for row in by_experiment["retrieval"] for metric in ("precision", "recall")
    ]
    bar_chart(path / "retrieval.svg", "Retrieval on six synthetic queries",
              "Macro-average with a shared MiniLM and FAISS index", retrieval, 100, "%")
