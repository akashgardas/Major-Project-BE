"""Exercise the Phase 9D runner without real credentials or network requests."""
import json

import httpx
import pytest

from app.rosetta.schemas import GenerationResponse
from evaluation import run_live
from evaluation.fixtures import roadmap
from evaluation.live_scoring import score


@pytest.fixture
def run_mocked(monkeypatch, tmp_path):
    def run(*, failure=None, budget="20", finish="stop", prompt_keys=False, missing_tokens_at=None):
        outbound = []

        def send(request):
            provider = "gemini" if request.url.host == "generativelanguage.googleapis.com" else "groq"
            outbound.append((provider, json.loads(request.content)))
            if failure and len(outbound) == failure[0]:
                if failure[1] == "timeout":
                    raise httpx.ReadTimeout("Synthetic timeout", request=request)
                detail = failure[2] if len(failure) > 2 else {}
                return httpx.Response(failure[1], json={"error": detail})
            text = "Answer: 2\nExplanation: Double both parts. Café. groq-synthetic-test-key"
            usage = len(outbound) != missing_tokens_at
            if provider == "gemini":
                return httpx.Response(200, json={
                    "candidates": [{"content": {"role": "model", "parts": [{"text": text}]},
                                    "finishReason": "STOP" if finish == "stop" else "MAX_TOKENS"}],
                    **({"usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 15, "totalTokenCount": 35}}
                       if usage else {}),
                })
            return httpx.Response(200, json={
                "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": finish}],
                **({"usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35}} if usage else {}),
            })

        def client(ledger):
            return httpx.Client(
                transport=httpx.MockTransport(send), trust_env=False,
                event_hooks={"request": [ledger.count], "response": [ledger.observe_response]},
            )

        output = tmp_path / "live-fixture.json"
        monkeypatch.setattr(run_live, "new_http_client", client)
        if prompt_keys:
            monkeypatch.delenv("LEARNSPHERE_EVAL_GEMINI_KEY", raising=False)
            monkeypatch.delenv("LEARNSPHERE_EVAL_GROQ_KEY", raising=False)
            monkeypatch.setattr("sys.stdin.isatty", lambda: True)
            keys = iter(("gemini-synthetic-test-key", "groq-synthetic-test-key"))
            monkeypatch.setattr(run_live.getpass, "getpass", lambda _prompt: next(keys))
        else:
            monkeypatch.setenv("LEARNSPHERE_EVAL_GEMINI_KEY", "gemini-synthetic-test-key")
            monkeypatch.setenv("LEARNSPHERE_EVAL_GROQ_KEY", "groq-synthetic-test-key")
        monkeypatch.setattr("sys.argv", [
            "run_live", "--enable-live", "--confirm-free-tier", "--budget", budget, "--output", str(output),
            *(["--prompt-keys"] if prompt_keys else []),
        ])
        run_live.main()
        raw = output.read_text(encoding="utf-8")
        assert "synthetic-test-key" not in raw
        if any(row["outcome"] == "successful" for row in json.loads(raw)["trials"]):
            assert "Café" in raw and "[redacted]" in raw
        return json.loads(raw), outbound

    return run


def test_paired_sdk_requests_use_equivalent_inputs_and_reach_total_cap(run_mocked):
    report, outbound = run_mocked()
    assert report["provider_requests"] == len(outbound) == 20
    assert report["summary"]["response_pairs"] == 10
    cases = json.loads(run_live.CASES_PATH.read_text())
    for index, case in enumerate(cases):
        pair = dict(outbound[2 * index:2 * index + 2])
        gemini = pair["gemini"]
        groq = pair["groq"]
        assert gemini["contents"][-1]["parts"][0]["text"] == groq["messages"][-1]["content"]
        assert gemini["generationConfig"]["maxOutputTokens"] == groq.get("max_tokens", groq.get("max_completion_tokens"))
        assert (gemini["generationConfig"].get("responseMimeType") == "application/json") == (case["task"] != "explanation")
        assert (groq.get("response_format", {}).get("type") == "json_object") == (case["task"] != "explanation")
    assert [provider for provider, _ in outbound[:4]] == ["gemini", "groq", "groq", "gemini"]
    assert all(row["usage"]["total_tokens"] == 35 for row in report["trials"])


@pytest.mark.parametrize(("failure", "reason"), [
    ((1, 429), "quota_exhausted"), ((2, 402), "billing_error"), ((3, 403), "access_denied"),
    ((4, 400), "provider_error"), ((2, 401), "authentication_error"),
    ((1, 503, {"status": "RESOURCE_EXHAUSTED"}), "quota_exhausted"),
    ((2, 503, {"code": "billing_hard_limit_reached"}), "billing_error"),
    ((4, 500, {"message": "Payment required. Check your billing details."}), "billing_error"),
])
def test_error_stops_both_provider_arms_without_retry(run_mocked, failure, reason):
    report, outbound = run_mocked(failure=failure)
    assert report["provider_requests"] == len(outbound) == failure[0]
    assert report["stop_reason"] == reason
    assert report["trials"][failure[0] - 1]["http_status"] == failure[1]
    assert all(row["status"] == "run_stopped" for row in report["trials"][failure[0]:])


@pytest.mark.parametrize(("failure", "category"), [
    ((1, 500), "transient_http_error"), ((2, 502), "transient_http_error"),
    ((4, 503), "transient_http_error"), ((3, 504), "transient_http_error"),
    ((1, "timeout"), "timeout"), ((2, "timeout"), "timeout"), ((3, 408), "timeout"),
])
def test_transient_failures_continue_and_do_not_count_as_pairs(run_mocked, failure, category):
    report, outbound = run_mocked(failure=failure)
    assert report["provider_requests"] == len(outbound) == 20
    assert report["stop_reason"] == "completed_with_failures"
    failed = report["trials"][failure[0] - 1]
    assert failed["status"] == category
    assert failed["outcome"] == "failed"
    assert failed["outbound_requests"] == 1
    assert report["summary"]["response_pairs"] == 9
    assert failed["case"] not in report["summary"]["paired_cases"]
    assert report["summary"]["providers"][failed["provider"]]["outcomes"] == {
        "successful": 9, "failed": 1, "skipped": 0,
    }
    assert report["summary"]["paired_total_token_samples"] == 9


def test_small_budget_hidden_input_and_missing_paired_usage(run_mocked):
    report, outbound = run_mocked(budget="6", prompt_keys=True, missing_tokens_at=2)
    assert report["provider_requests"] == len(outbound) == 6
    assert report["summary"]["response_pairs"] == 3
    assert report["summary"]["paired_total_token_samples"] == 2
    assert {row["status"] for row in report["trials"][6:]} == {"outside_budget"}
    assert report["summary"]["providers"]["gemini"]["outcomes"] == {"successful": 3, "failed": 0, "skipped": 7}


def test_truncated_outputs_remain_out_of_successful_pairs(run_mocked):
    report, outbound = run_mocked(budget="6", finish="length")
    assert len(outbound) == 6
    assert {row["status"] for row in report["trials"][:6]} == {"incomplete_response"}
    assert report["summary"]["response_pairs"] == 0


def test_hidden_input_disallows_echo_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.argv", [
        "run_live", "--enable-live", "--confirm-free-tier", "--prompt-keys", "--output", str(tmp_path / "test.json"),
    ])

    def unmasked(_prompt):
        import warnings

        warnings.warn("would echo", run_live.getpass.GetPassWarning)
        pytest.fail("Fallback reached an unmasked credential prompt")

    monkeypatch.setattr(run_live.getpass, "getpass", unmasked)
    with pytest.raises(SystemExit) as error:
        run_live.main()
    assert error.value.code == 2
    assert not list(tmp_path.iterdir())


def test_budget_guard_rejects_duplicate_and_non_study_requests():
    ledger = run_live.RequestBudget(2)
    request = httpx.Request("POST", run_live.ENDPOINTS["groq"])
    ledger.reserve("groq")
    with pytest.raises(RuntimeError):
        ledger.count(httpx.Request("POST", run_live.ENDPOINTS["gemini"]))
    ledger.count(request)
    with pytest.raises(RuntimeError):
        ledger.count(request)
    ledger.reserve("groq")
    ledger.count(request)
    ledger.reserve("groq")
    with pytest.raises(RuntimeError):
        ledger.count(request)
    assert ledger.sent == 2


@pytest.mark.parametrize("args", [[], ["--enable-live"], ["--enable-live", "--budget", "22"]])
def test_cli_gate_never_starts_experiment(monkeypatch, args):
    monkeypatch.setattr("sys.argv", ["run_live", *args])

    def unexpected(*_args):
        pytest.fail("Experiment started without authorization")

    monkeypatch.setattr(run_live, "run_pair_suite", unexpected)
    if args:
        with pytest.raises(SystemExit) as error:
            run_live.main()
        assert error.value.code == 2
    else:
        run_live.main()


def test_scoring_distinguishes_structure_and_reference_answers():
    explanation, mcq, course, *_ = json.loads(run_live.CASES_PATH.read_text())

    def response(text):
        return GenerationResponse(text=text, model="fixture", finish_reason="stop")

    assert score(explanation, response("Answer: 2\nExplanation: Double both terms.")) == {
        "structural_valid": True, "reference_match": True,
    }
    assert score(explanation, response("Answer: 3\nExplanation: Text.")) == {
        "structural_valid": True, "reference_match": False,
    }
    question = {
        "question_text": mcq["question"], "options": ["12", "20", "7", "4"], "correct_option": 0,
        "difficulty": "easy", "explanation": "Multiply 3 by 4.", "subtopic": "Area",
    }
    assert score(mcq, response(json.dumps({"questions": [question]})))["reference_match"] is True
    question["correct_option"] = 2
    assert score(mcq, response(json.dumps({"questions": [question]}))) == {
        "structural_valid": True, "reference_match": False,
    }
    graph = roadmap(["Data", "Center", "Spread"])
    assert score(course, response(json.dumps(graph))) == {"structural_valid": True, "reference_match": None}
    assert score(course, response("{}")) == {"structural_valid": False, "reference_match": None}
