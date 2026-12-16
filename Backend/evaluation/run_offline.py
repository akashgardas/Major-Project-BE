"""Run the reproducible offline Phase 9C suite from the Backend directory."""
import argparse
import hashlib
import json
import os
import platform
from contextlib import chdir
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory


def write_trials(path, metadata, rows):
    with path.open("w", encoding="utf-8", newline="\n") as output:
        output.write('{"metadata": ' + json.dumps(metadata, indent=2) + ',\n"trials": [\n')
        output.write(",\n".join(json.dumps(row, separators=(",", ":")) for row in rows))
        output.write("\n]}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embedding-snapshot", type=Path, required=True, help="Local all-MiniLM-L6-v2 snapshot")
    parser.add_argument("--output", type=Path, default=Path("evaluation/phase9c_results"))
    parser.add_argument("--repeats", type=int, default=100)
    parser.add_argument("--warmups", type=int, default=10)
    args = parser.parse_args()
    if args.repeats < 1 or args.warmups < 0:
        parser.error("Use at least one repeat and a nonnegative warmup count")
    snapshot = args.embedding_snapshot.resolve()
    weights = snapshot / "model.safetensors"
    if not weights.is_file() or not (snapshot / "modules.json").is_file():
        parser.error("Supply an existing all-MiniLM-L6-v2 snapshot directory with model.safetensors and modules.json")
    output = args.output.resolve()

    with TemporaryDirectory(prefix="learnsphere-phase9c-") as directory, chdir(directory):
        os.environ.update({
            "DATABASE_URL": "sqlite://", "JWT_SECRET": "synthetic-evaluation-key-for-local-test-only",
            "PYTHON_DOTENV_DISABLED": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
            "LLM_EXECUTION_MONITORING_ENABLED": "false", "LLM_PERFORMANCE_ROUTING_ENABLED": "false",
            "LLM_JUDGE_ENABLED": "false", "LLM_MAX_GENERATION_ATTEMPTS": "3",
            "LLM_EXECUTION_DEADLINE_SECONDS": "4", "LLM_TASK_PROVIDER_ORDER": "{}",
        })
        from .application_benchmark import retrieval_trials, workflow_trials
        from .fixtures import DATASET, dataset
        from .orchestration_benchmark import (
            evaluation_trials, fallback_trials, performance_trials, roadmap_trials, routing_trials,
        )
        from .provider_benchmark import provider_trials
        from .reporting import write_report

        data = dataset()
        groups = (
            provider_trials(data, args.repeats, args.warmups), routing_trials(data), evaluation_trials(data),
            fallback_trials(data), performance_trials(data), retrieval_trials(data, snapshot), roadmap_trials(data),
            workflow_trials(data),
        )
        rows = [row for group in groups for row in group]
    with weights.open("rb") as stream:
        embedding_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    metadata = {
        "mode": "offline", "python": platform.python_version(), "platform": platform.platform(),
        "processor": platform.processor(), "database": "disposable SQLite", "live_provider_requests": 0,
        "provider_warmups_per_case": args.warmups, "provider_repeats_per_case": args.repeats,
        "dataset_sha256": hashlib.sha256(DATASET.read_bytes()).hexdigest(),
        "dataset_counts": {key: len(values) for key, values in data.items()},
        "embedding": "sentence-transformers/all-MiniLM-L6-v2", "embedding_snapshot": snapshot.name,
        "embedding_weights_sha256": embedding_hash,
        "dependencies": {name: version(name) for name in (
            "llm-rosetta", "google-genai", "httpx", "pydantic", "langchain-community", "langchain-huggingface",
            "sentence-transformers", "faiss-cpu", "rank-bm25", "torch", "sqlalchemy", "fastapi",
        )},
    }
    output.mkdir(parents=True, exist_ok=True)
    write_trials(output / "trials.json", metadata, rows)
    write_report(output, rows, metadata)
    print(f"Wrote {len(rows)} trials to {output}")


if __name__ == "__main__":
    main()
