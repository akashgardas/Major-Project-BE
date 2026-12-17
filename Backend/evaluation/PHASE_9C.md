# Phase 9C research evaluation

This directory contains an offline benchmark and a separately gated live compatibility probe. The prior RAG smoke inputs and legacy script are independent of this evaluation.

## Reproduce the offline run

Use Python 3.11 and the backend's existing dependencies. The run requires a locally available snapshot of `sentence-transformers/all-MiniLM-L6-v2`. The recorded run used revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`; the weights' SHA-256 and package versions are in the trial metadata. If the model is absent, stage the public snapshot in the local Hugging Face cache before running the benchmark.

From `Major-Project-BE(old)/Backend`, in PowerShell with the backend Python environment active:

```powershell
$researchSnapshot = Join-Path $env:USERPROFILE '.cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2/snapshots/1110a243fdf4706b3f48f1d95db1a4f5529b4d41'
python -m evaluation.run_offline --embedding-snapshot $researchSnapshot --repeats 100 --warmups 10 --output evaluation/reproduced
$env:DATABASE_URL = 'sqlite://'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:HF_HUB_OFFLINE = '1'
$env:LEARNSPHERE_TEST_PG_PORT = ''
$researchBackend = (Get-Location).Path
$researchTestDir = New-Item -ItemType Directory (Join-Path $env:TEMP ('learnsphere-test-' + [guid]::NewGuid()))
Push-Location $researchTestDir.FullName
try { python -m pytest "$researchBackend/tests" -q } finally { Pop-Location }
```

The benchmark imports the app from a disposable working directory with dotenv loading disabled. SQLite workflow files are discarded when the run ends. Local embeddings and all inference fixtures remain on the machine. A rerun should reproduce discrete fixture outcomes with matching dependencies and model weights. Latency values depend on the local environment and load.

## Dataset

[dataset.json](dataset.json) contains hand-authored educational and application fixtures. Questions span basic mathematics, programming and reading comprehension. Documents describe fictional classroom kits, plants and robots with names, exact identifiers, paraphrases, distractors and one query requiring two passages. Cases were selected to exercise specific branches and failure classes. Repeated timings use the same fixtures.

| Input group | Count | Expected output |
| --- | ---: | --- |
| Educational questions | 3 | Short reference answers, including a Unicode example |
| MCQ items | 5 | Four options, labeled zero-based key, explanation, subtopic and difficulty |
| Document corpus and grounded questions | 12 passages, 6 questions | Relevant passage IDs and reference answer for each query |
| Evaluator cases | 14 | Five structurally eligible and nine invalid responses, including malformed JSON, out-of-range keys, duplicates, truncation and citation defects |
| Task routing cases | 10 | Expected first provider or policy rejection |
| Convergence scenarios | 8 | Healthy, recoverable, unrecoverable or safety-terminal outcomes |
| Performance-routing scenarios | 4 | Expected first provider derived from labeled history conditions and separate simulated holdout outcomes |
| Roadmap graph cases | 10 | Two accepted graph patterns and eight failures |
| Personalized course objectives | 2 | Current and target level, study constraints, weak concepts and a valid topic graph after a scripted correction |
| Planner objectives and controls | 6 | Four completions, one pause for approval and one terminal failure |

Fixture builders create the exact graph variants and response payloads from these labels. The provider-processing experiment expands the educational and MCQ fixtures to seven distinct request/response pairs per provider, including a length termination and zero, one and two stop sequences.

## Method and endpoints

- **Provider processing.** Run direct native request construction and response parsing against the same fixture transport as the production Rosetta handlers. Gemini uses typed Google SDK request configuration and mock SDK responses. Groq uses HTTPX MockTransport and native Chat Completions JSON. The mock endpoints return frozen payloads. An independent labeled oracle compares eight request fields and four response fields per trial. Groq's documented scalar and list stop representations are compared as equivalent sequence lists. A compatible trial passes all 12 fields. The token group checks prompt, completion, total and reasoning values together. The comparator does not claim network compatibility or support for untested fields. [Groq API reference](https://console.groq.com/docs/api-reference)
- **Overhead.** Use `perf_counter_ns` with one thread of trial execution and alternating arm order. Exclude 10 warmups per case and record 100 paired timings per case. Report median and nearest-rank p95. Request time runs to fixture entry, response normalization starts at fixture exit, and total includes both and the local fixture cost. For Groq these windows also include relevant HTTPX plumbing and JSON work. Paired differences subtract direct time from Rosetta time for each repetition before aggregation.
- **Routing.** Compare a pinned Gemini rule with the application task router under the same model registry, capability constraints and requests. Both enforce request compatibility and can reject invalid inputs. Routing correctness uses the independently labeled expected first decision. The performance arm enables the real router's ranking against synthetic `ModelPerformance` summaries. Training counts and acceptance rates are calculated from fixture histories with 10 samples required per model. Separate holdout status labels score selected-provider success. Synthetic latency inputs and measured local decision time are reported independently.
- **Evaluator.** Compare accepting every fixture with running the production local evaluator and shared MCQ validator. Both arms see the same normalized provider responses. Invalid response detection is rejected-invalid divided by all invalid cases. False acceptance is accepted-invalid divided by all invalid cases. False rejection is rejected-valid divided by all valid cases. Accepted structured validity is structurally eligible MCQ responses divided by accepted MCQ responses. Truncation and refusal fail eligibility. The optional model judge is disabled.
- **Convergence.** Run the same local evaluator, three attempts and four-second deadline in both arms. With fallback disabled, remove alternate providers and retain same-provider retry behavior. With fallback enabled, keep the configured alternate. Use pinned Groq primary fixtures and mocked Gemini alternate responses or a simulated typed error. Recovery uses completed alternate attempts divided by primary-failure cases and also reports the eligible subset. A safety block is terminal. The wall time includes production retry delays.
- **Retrieval.** Build one FAISS index using normalized, locally computed MiniLM embeddings on CPU. Compare top-two vector hits and top-two outputs of the production BM25 and reciprocal rank fusion retriever with the same index and unmodified queries. Warm both paths and alternate order. Report macro-average precision (relevant hits divided by two) and recall (relevant hits divided by labeled passages per query). Setup, query rewrite, reranking and grounded answer generation are outside this timed stage.
- **Roadmaps.** Run the curriculum validator on valid and purposely mutated graphs. Separately call the production roadmap generation service with synthetic preferences and evidence. Script an invalid first graph and valid corrected graph, and record prompt context forwarding and structural acceptance. The benchmark does not score whether content matches a pedagogically appropriate progression.
- **Workflows.** Run the production FastAPI planner routes using authenticated synthetic users and a fresh disposable SQLite file per objective. Exercise approval, submission, continuation, challenge creation and persisted status where applicable. Report overall completions, completion among expected-to-complete cases and exact expected kind/status outcomes.

## Recorded artifacts

- [Trial results and environment](phase9c_results/trials.json)
- [Aggregate metrics](phase9c_results/metrics.json) and [comparative tables](phase9c_results/tables.md)
- [Rosetta overhead plot](phase9c_results/translation_overhead.svg) and [retrieval plot](phase9c_results/retrieval.svg), rendered by the standard-library report generator

## IEEE paper findings summary

In a controlled offline benchmark, Rosetta preserved all 8,400 checked field groups per adapter across 700 paired trials each, with median paired overhead of 0.605 ms for Gemini and 0.454 ms for Groq. Task-based routing matched 10/10 labeled decisions, compared with 8/10 for fixed routing. The local evaluator detected 9/9 invalid responses and rejected 0/5 valid ones. Automatic fallback recovered 5/7 primary failures, including all five eligible scenarios, compared with 0/7 with fallback disabled. Performance-aware routing matched 4/4 scripted decisions versus 2/4 for fixed routing. Semantic and hybrid retrieval tied at 0.583 precision@2 and 1.000 recall@2 over six queries. The graph validator agreed with all ten labels, both corrective generation cases returned structurally valid graphs, and all four workflows expected to complete did so.

## Limitations and threats to validity

Fixture selection is purposive and small. Repeating seven cases gives a timing distribution on this host and does not expand independent task coverage. The direct native arm is a small comparison implementation and each vendor uses a different fixture boundary. Cross-provider timing differences reflect local implementation and transport work. Scripted histories, errors, usage and recovery primarily establish policy execution. The scores provide no estimate of provider uptime, real inference latency, actual token consumption or production traffic outcomes. The six retrieval queries share a small corpus, with full recall leaving no room to show a gain at this cutoff. The curated judgments cover only the supplied passages. Roadmap, evaluator and planner measurements concern structural and operational correctness. Factual accuracy, claim-level grounding, curriculum quality, and student learning effectiveness require independent evaluation. Hosted browser flows, auth and permissions require the existing manual live application checklist.

## Optional live probe

No live provider run was made for the recorded offline evaluation. The optional probe now uses the [Phase 9D paired procedure and PowerShell commands](PHASE_9D.md).
