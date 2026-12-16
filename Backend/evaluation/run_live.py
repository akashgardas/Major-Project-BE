"""Run the paired Phase 9D experiment only after explicit free-tier confirmation."""
import argparse
import getpass
import hashlib
import json
import os
import sys
import warnings
from collections import Counter
from contextlib import ExitStack, chdir
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

CASES_PATH = Path(__file__).with_name("live_cases.json")
MAX_REQUESTS = 20
TIMEOUT_SECONDS = 30
TRANSIENT_STATUSES = {500, 502, 503, 504}
TERMINAL_STATUSES = {
    401: "authentication_error", 402: "billing_error", 403: "access_denied", 429: "quota_exhausted",
}
TERMINAL_ERROR_CODES = {
    "insufficient_quota": "quota_exhausted", "quota_exceeded": "quota_exhausted",
    "rate_limit_exceeded": "quota_exhausted", "resource_exhausted": "quota_exhausted",
    "billing_error": "billing_error", "billing_disabled": "billing_error",
    "billing_hard_limit_reached": "billing_error", "payment_required": "billing_error",
    "invalid_api_key": "authentication_error", "unauthenticated": "authentication_error",
    "permission_denied": "access_denied",
}
TERMINAL_ERROR_PHRASES = {
    "billing_error": ("billing details", "billing is disabled", "billing limit", "payment required"),
    "quota_exhausted": ("quota exceeded", "exceeded your current quota", "insufficient quota", "rate limit exceeded"),
    "authentication_error": ("invalid api key", "authentication failed"),
    "access_denied": ("permission denied", "access denied"),
}
MODELS = {"gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-20b"}
ENDPOINTS = {
    "gemini": f"https://generativelanguage.googleapis.com/v1beta/models/{MODELS['gemini']}:generateContent",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
}


class RequestBudget:
    """Count outbound HTTP requests across both SDK clients, with one permitted per trial."""

    def __init__(self, limit):
        if not 1 <= limit <= MAX_REQUESTS:
            raise ValueError("Invalid shared request budget")
        self.limit = limit
        self.sent = 0
        self.provider = None
        self.http_status = None
        self.terminal_error = None

    def reserve(self, provider):
        self.provider = provider
        self.http_status = None
        self.terminal_error = None

    def count(self, request):
        if (self.provider is None or self.sent >= self.limit or request.method != "POST"
                or str(request.url).split("?", 1)[0] != ENDPOINTS[self.provider]):
            raise RuntimeError("Request outside paired experiment budget or endpoint")
        self.provider = None
        self.sent += 1

    def observe_response(self, response):
        self.http_status = response.status_code
        self.terminal_error = TERMINAL_STATUSES.get(self.http_status)
        if self.terminal_error or self.http_status not in TRANSIENT_STATUSES:
            return
        # An explicit fatal provider error takes priority over a generic server status.
        try:
            response.read()
            detail = response.json().get("error", {})
            if isinstance(detail, dict):
                for name in ("code", "type", "status"):
                    value = detail.get(name)
                    if isinstance(value, str) and value.casefold() in TERMINAL_ERROR_CODES:
                        self.terminal_error = TERMINAL_ERROR_CODES[value.casefold()]
                        return
                message = detail.get("message")
                if isinstance(message, str):
                    message = message.casefold()
                    self.terminal_error = next((
                        reason for reason, phrases in TERMINAL_ERROR_PHRASES.items()
                        if any(phrase in message for phrase in phrases)
                    ), None)
        except (AttributeError, ValueError):
            pass


def new_http_client(budget):
    import httpx

    return httpx.Client(
        timeout=TIMEOUT_SECONDS, trust_env=False, follow_redirects=False,
        event_hooks={"request": [budget.count], "response": [budget.observe_response]},
    )


def build_clients(stack, budget, keys):
    from google import genai
    from google.genai import types
    from pydantic import SecretStr

    from app.rosetta.gemini import GeminiProvider
    from app.rosetta.groq import GroqProvider
    from app.rosetta.handler import GenerationHandler

    gemini_http = stack.enter_context(new_http_client(budget))
    groq_http = stack.enter_context(new_http_client(budget))
    gemini = genai.Client(
        api_key=keys["gemini"], vertexai=False,
        http_options=types.HttpOptions(
            api_version="v1beta", base_url="https://generativelanguage.googleapis.com",
            httpx_client=gemini_http, timeout=TIMEOUT_SECONDS * 1000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    stack.callback(gemini.close)
    return {
        "gemini": GenerationHandler(model=MODELS["gemini"], provider=GeminiProvider(gemini)),
        "groq": GenerationHandler(model=MODELS["groq"], provider=GroqProvider(
            model=MODELS["groq"], api_key=SecretStr(keys["groq"]), client=groq_http,
        )),
    }


def summarize(rows):
    by_case = {}
    for row in rows:
        by_case.setdefault(row["case"], {})[row["provider"]] = row
    pairs = [pair for pair in by_case.values() if all(
        provider in pair and pair[provider]["outcome"] == "successful" for provider in MODELS
    )]
    token_pairs = [pair for pair in pairs if all(
        pair[provider]["usage"] and pair[provider]["usage"]["total_tokens"] is not None for provider in MODELS
    )]
    summary = {}
    for provider in MODELS:
        provider_rows = [row for row in rows if row["provider"] == provider]
        paired = [pair[provider] for pair in pairs]
        counts = Counter(row["outcome"] for row in provider_rows)
        tokens = [pair[provider]["usage"]["total_tokens"] for pair in token_pairs]
        summary[provider] = {
            "outcomes": {name: counts[name] for name in ("successful", "failed", "skipped")},
            "status_counts": dict(Counter(row["status"] for row in provider_rows)),
            "paired": measure(paired),
            "paired_by_task": {
                task: measure([row for row in paired if row["task"] == task])
                for task in ("explanation", "mcq", "roadmap")
            },
            "paired_median_total_tokens": median(tokens) if tokens else None,
        }
    return {
        "response_pairs": len(pairs), "paired_cases": [pair["gemini"]["case"] for pair in pairs],
        "paired_total_token_samples": len(token_pairs), "providers": summary,
    }


def measure(rows):
    references = [row["reference_match"] for row in rows if row["reference_match"] is not None]
    return {
        "responses": len(rows), "median_latency_ms": median(row["latency_ms"] for row in rows) if rows else None,
        "structurally_valid": sum(row["structural_valid"] for row in rows),
        "reference_matches": sum(references), "reference_samples": len(references),
    }


def build_schedule(cases, limit):
    schedule = []
    for index, case in enumerate(cases):
        order = tuple(MODELS) if index % 2 == 0 else tuple(reversed(MODELS))
        for provider in order:
            schedule.append({
                "case": case["id"], "task": case["task"], "provider": provider, "usage": None,
                "outcome": "skipped", "status": "not_reached" if index < limit // 2 else "outside_budget",
                "outbound_requests": 0,
            })
    return schedule


def run_pair_suite(cases, keys, report, budget):
    from app.rosetta.handler import GenerationError, ProviderTimeout

    from .live_scoring import build_request, score

    with ExitStack() as stack:
        handlers = build_clients(stack, budget, keys)
        for index, case in enumerate(cases[:budget.limit // 2]):
            request = build_request(case)
            for row in report["trials"][2 * index:2 * index + 2]:
                provider = row["provider"]
                row.update(outcome="failed", status="interrupted")
                sent_before = budget.sent
                budget.reserve(provider)
                started = perf_counter()
                try:
                    result = handlers[provider].generate(request, timeout=TIMEOUT_SECONDS)
                except GenerationError as error:
                    status = budget.http_status or getattr(error, "status_code", None)
                    category = budget.terminal_error or TERMINAL_STATUSES.get(status)
                    if category is None:
                        if status in TRANSIENT_STATUSES:
                            category = "transient_http_error"
                        elif status == 408 or isinstance(error, ProviderTimeout):
                            category = "timeout"
                        else:
                            category = "provider_error"
                    row.update(status=category, http_status=status, error=type(error).__name__,
                               usage=error.usage.model_dump() if error.usage else None)
                except Exception:
                    row["status"] = "unexpected_error"
                else:
                    text, model = result.text, result.model
                    for key in keys.values():
                        text = text.replace(key, "[redacted]")
                        model = model.replace(key, "[redacted]")
                    row.update(finish_reason=result.finish_reason, response_model=model, text=text,
                               usage=result.usage.model_dump() if result.usage else None)
                    if result.finish_reason == "stop":
                        row.update(outcome="successful", status="response")
                    else:
                        row["status"] = "incomplete_response"
                finally:
                    row.update(latency_ms=(perf_counter() - started) * 1000,
                               outbound_requests=budget.sent - sent_before)
                if row["status"] != "response":
                    if row["status"] in {"transient_http_error", "timeout", "incomplete_response"}:
                        continue
                    return row["status"]
                row.update(score(case, result))
    return "completed_with_failures" if any(row["outcome"] == "failed" for row in report["trials"]) else "completed"


def read_keys(prompt_keys, parser):
    if not prompt_keys:
        keys = {provider: os.getenv(f"LEARNSPHERE_EVAL_{provider.upper()}_KEY", "").strip() for provider in MODELS}
    else:
        if not sys.stdin.isatty():
            parser.error("Hidden key input requires a terminal. Use an interactive PowerShell console.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                keys = {provider: getpass.getpass(f"{provider.title()} free-tier API key: ").strip() for provider in MODELS}
        except (getpass.GetPassWarning, OSError, EOFError, KeyboardInterrupt):
            parser.error("Hidden key input was unavailable or cancelled. No requests sent.")
    if not all(keys.values()):
        parser.error("Provide both dedicated free-tier keys using --prompt-keys or the evaluation key environment variables")
    return keys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable-live", action="store_true")
    parser.add_argument("--confirm-free-tier", action="store_true", help="Confirm both keys belong to free-only accounts")
    parser.add_argument("--prompt-keys", action="store_true", help="Read both keys from the terminal without echo")
    parser.add_argument("--budget", type=int, default=MAX_REQUESTS, choices=range(6, MAX_REQUESTS + 1, 2))
    parser.add_argument("--output", type=Path, help="New path for the live JSON report")
    args = parser.parse_args()
    if not args.enable_live:
        print("Live evaluation disabled. No requests sent.")
        return
    if not args.confirm_free_tier or args.output is None:
        parser.error("Live mode requires --confirm-free-tier and --output")
    output_path = args.output.resolve()
    if output_path.exists():
        parser.error("Use a new output path for each live run")
    case_bytes = CASES_PATH.read_bytes()
    cases = json.loads(case_bytes)
    report = {
        "mode": "live", "phase": "9D.1", "started_utc": datetime.now(timezone.utc).isoformat(),
        "models": MODELS, "request_budget": args.budget, "timeout_seconds": TIMEOUT_SECONDS,
        "dataset_sha256": hashlib.sha256(case_bytes).hexdigest(), "trials": build_schedule(cases, args.budget),
    }
    keys = read_keys(args.prompt_keys, parser)
    budget = RequestBudget(args.budget)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8") as output:
        report["stop_reason"] = "interrupted_or_setup_error"
        try:
            # Shared validators import application settings. Keep local dotenv files and database out of the run.
            with (TemporaryDirectory(prefix="learnsphere-phase9d-") as scratch, chdir(scratch),
                  patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1", "DATABASE_URL": "sqlite://"})):
                report["stop_reason"] = run_pair_suite(cases, keys, report, budget)
        except KeyboardInterrupt:
            report["stop_reason"] = "interrupted"
        except Exception:
            report["stop_reason"] = "setup_or_evaluation_error"
        finally:
            for row in report["trials"]:
                if row["status"] == "not_reached":
                    row["status"] = "run_stopped"
                elif row["outcome"] == "successful" and "structural_valid" not in row:
                    row.update(outcome="failed", status="scoring_interrupted")
            report["provider_requests"] = budget.sent
            report["summary"] = summarize(report["trials"])
            json.dump(report, output, indent=2, ensure_ascii=False)
            output.write("\n")
    print(f'{report["stop_reason"]}: recorded {budget.sent} outbound requests in {output_path}')


if __name__ == "__main__":
    main()
