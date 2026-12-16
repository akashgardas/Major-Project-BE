"""Paired vendor-native and Rosetta adapter workloads over in-process fixtures."""
import json
from time import perf_counter_ns
from types import SimpleNamespace

import httpx
from google.genai import types
from pydantic import SecretStr

from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL
from app.rosetta.gemini import GeminiProvider
from app.rosetta.groq import GroqProvider
from app.rosetta.handler import GenerationHandler
from app.rosetta.schemas import GenerationOptions

from .fixtures import GROQ_MODEL, mcqs, prompt

MODELS = {"gemini": GEMINI_DEFAULT_MODEL, "groq": GROQ_MODEL}
USAGE = {"prompt_tokens": 36, "completion_tokens": 24, "total_tokens": 60, "reasoning_tokens": 3}


class WireFixture:
    def __init__(self, provider, answer, *, status=200, finish="stop"):
        self.provider = provider
        self.answer = answer
        self.status = status
        self.finish = finish
        self.request = None
        self.started = self.finished = 0

    def gemini(self, *, model, contents, config):
        self.started = perf_counter_ns()
        self.request = {"model": model, "contents": contents, "config": config}
        response = types.GenerateContentResponse.model_validate({
            "modelVersion": model,
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": self.answer}]},
                "finishReason": {"stop": "STOP", "length": "MAX_TOKENS"}[self.finish],
            }],
            "usageMetadata": {
                "promptTokenCount": USAGE["prompt_tokens"],
                "candidatesTokenCount": USAGE["completion_tokens"],
                "totalTokenCount": USAGE["total_tokens"],
                "thoughtsTokenCount": USAGE["reasoning_tokens"],
            },
        })
        self.finished = perf_counter_ns()
        return response

    def groq(self, request):
        self.started = perf_counter_ns()
        self.request = json.loads(request.content)
        if self.status == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if self.status == "malformed_native":
            return httpx.Response(200, json={"choices": "not-an-array"})
        if self.status == "safety":
            return httpx.Response(400, json={"error": {"code": "content_filter"}})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": "synthetic_http_error"}})
        response = httpx.Response(200, json={
            "model": MODELS["groq"],
            "choices": [{"message": {"role": "assistant", "content": self.answer}, "finish_reason": self.finish}],
            "usage": {**{key: USAGE[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
                      "completion_tokens_details": {"reasoning_tokens": USAGE["reasoning_tokens"]}},
        })
        self.finished = perf_counter_ns()
        return response


def direct_gemini(wire, request):
    generation = request.generation
    native = wire.gemini(
        model=MODELS["gemini"],
        contents=[
            {"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.content}]}
            for m in request.messages if m.role != "system"
        ],
        config=types.GenerateContentConfig(
            system_instruction=next(m.content for m in request.messages if m.role == "system"),
            temperature=generation.temperature, top_p=generation.top_p,
            max_output_tokens=generation.max_tokens, stop_sequences=generation.stop_sequences,
            seed=generation.seed, response_mime_type=(
                "application/json" if request.response_format == "json_object" else None
            ), automatic_continuation=False,
        ),
    )
    candidate = native.candidates[0]
    return {
        "text": candidate.content.parts[0].text,
        "model": native.model_version,
        "finish_reason": {"STOP": "stop", "MAX_TOKENS": "length"}[candidate.finish_reason],
        "usage": {
            "prompt_tokens": native.usage_metadata.prompt_token_count,
            "completion_tokens": native.usage_metadata.candidates_token_count,
            "total_tokens": native.usage_metadata.total_token_count,
            "reasoning_tokens": native.usage_metadata.thoughts_token_count,
        },
    }


def direct_groq(client, request):
    generation = request.generation
    body = {
        "model": MODELS["groq"], "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        "temperature": generation.temperature, "top_p": generation.top_p, "seed": generation.seed,
        "max_completion_tokens": generation.max_tokens, "stop": generation.stop_sequences,
        "include_reasoning": False,
    }
    if request.response_format == "json_object":
        body["response_format"] = {"type": "json_object"}
    native = client.post(
        "https://api.groq.com/openai/v1/chat/completions", json=body,
        headers={"Authorization": "Bearer synthetic-offline"}, follow_redirects=False,
    ).raise_for_status().json()
    choice = native["choices"][0]
    usage = native["usage"]
    return {
        "text": choice["message"]["content"], "model": native["model"], "finish_reason": choice["finish_reason"],
        "usage": {**{key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")},
                  "reasoning_tokens": usage["completion_tokens_details"]["reasoning_tokens"]},
    }


def request_fields(provider, native):
    """Read the vendor fields into comparable semantic values."""
    if provider == "gemini":
        config = native["config"].model_dump(exclude_none=True)
        contents = [types.Content.model_validate(item) for item in native["contents"]]
        system = config["system_instruction"]
        if isinstance(system, dict):
            system = "".join(part["text"] for part in system["parts"])
        elif isinstance(system, list):
            system = "".join(part["text"] if isinstance(part, dict) else part for part in system)
        messages = [("system", system)] + [
            ("assistant" if item.role == "model" else item.role, "".join(p.text for p in item.parts))
            for item in contents
        ]
        return {
            "model": native["model"], "messages": messages, "temperature": config["temperature"],
            "top_p": config["top_p"], "max_tokens": config["max_output_tokens"], "seed": config["seed"],
            "stop": config.get("stop_sequences"),
            "format": "json_object" if config.get("response_mime_type") == "application/json" else "text",
        }
    stop = native.get("stop")
    return {
        "model": native["model"], "messages": [(m["role"], m["content"]) for m in native["messages"]],
        "temperature": native["temperature"], "top_p": native["top_p"], "seed": native["seed"],
        "max_tokens": native.get("max_completion_tokens", native.get("max_tokens")),
        "stop": [stop] if isinstance(stop, str) else stop,
        "format": native.get("response_format", {}).get("type", "text"),
    }


def provider_trials(data, repeats, warmups):
    options = GenerationOptions(temperature=0.2, top_p=0.8, max_tokens=256, seed=17, stop_sequences=["<end>"])
    cases = [
        (row["id"], prompt(row["question"], history=True, options=options), row["answer"], "stop")
        for row in data["education"]
    ]
    cases.extend([
        ("native-mcq", prompt("Return five arithmetic MCQs as one JSON object.", structured=True, options=options),
         json.dumps(mcqs(data)), "stop"),
        ("native-length", prompt("Explain fractions briefly.", options=options), "A fraction", "length"),
        ("native-stop-list", prompt("Define a triangle.", options=options.model_copy(
            update={"stop_sequences": ["<end>", "<done>"]},
        )), "A triangle is a polygon with three sides.", "stop"),
        ("native-no-stop", prompt("Define a triangle.", options=options.model_copy(
            update={"stop_sequences": None},
        )), "A triangle is a polygon with three sides.", "stop"),
    ])
    for provider, model in MODELS.items():
        for identifier, request, answer, finish in cases:
            wire = WireFixture(provider, answer, finish=finish)
            with httpx.Client(transport=httpx.MockTransport(wire.groq), trust_env=False) as client:
                adapter = (GeminiProvider(SimpleNamespace(models=SimpleNamespace(generate_content=wire.gemini)))
                           if provider == "gemini" else GroqProvider(
                               model=model, api_key=SecretStr("synthetic-offline"), client=client,
                           ))
                handler = GenerationHandler(model=model, provider=adapter)

                def run(arm):
                    started = perf_counter_ns()
                    if arm == "rosetta":
                        result = handler.generate(request)
                    elif provider == "gemini":
                        result = direct_gemini(wire, request)
                    else:
                        result = direct_groq(client, request)
                    stopped = perf_counter_ns()
                    if arm == "rosetta":
                        result = result.model_dump()
                    expected = {
                        "model": model, "messages": [(m.role, m.content) for m in request.messages],
                        "temperature": options.temperature, "top_p": options.top_p, "seed": options.seed,
                        "max_tokens": options.max_tokens, "stop": request.generation.stop_sequences,
                        "format": request.response_format,
                    }
                    fields = request_fields(provider, wire.request)
                    checks = {f"request_{k}": fields[k] == value for k, value in expected.items()}
                    checks.update({f"response_{k}": result[k] == value for k, value in {
                        "text": answer, "model": model, "finish_reason": finish, "usage": USAGE,
                    }.items()})
                    return {
                        "latency_ms": (stopped - started) / 1e6,
                        "request_ms": (wire.started - started) / 1e6,
                        "normalization_ms": (stopped - wire.finished) / 1e6,
                        "checks": checks, "compatible": all(checks.values()), "fixture_usage": result["usage"],
                        "native_stop": wire.request["config"].stop_sequences if provider == "gemini"
                        else wire.request.get("stop"),
                    }

                for repetition in range(-warmups, repeats):
                    order = ("direct", "rosetta") if repetition % 2 == 0 else ("rosetta", "direct")
                    pair = {arm: run(arm) for arm in order}
                    if repetition >= 0:
                        for arm in order:
                            yield {"experiment": "provider_processing", "case": identifier, "arm": arm,
                                   "provider": provider, "repetition": repetition, **pair[arm]}
