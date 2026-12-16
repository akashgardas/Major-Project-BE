# Phase 9E final experimental report

## Proposed architecture and contributions

LearnSphere uses a layered architecture. The React client calls authenticated FastAPI routes, which invoke educational services for tutoring, assessment, practice, planning and roadmaps. The application core owns task routing, response evaluation, bounded convergence, and telemetry-based model selection. LLM-Rosetta translates a common request representation into Gemini or Groq payloads and normalizes provider responses. Retrieval combines a MiniLM/FAISS semantic index with BM25 and reciprocal rank fusion. Course generation uses student learning preferences and evidence to propose curriculum graphs, and a local validator checks hierarchy, prerequisite ordering and reachability before persistence. The short-term planner separately coordinates educational tools, approval steps and student participation.

The contributions evaluated here are a common multi-provider interface, task-specific response and recovery controls, a paired evaluation of provider interoperability, and locally verifiable graph and workflow behavior. The evaluations cover specific implementation properties on synthetic cases.

## Experimental methodology

| Evidence | Unit and comparison | Conditions |
| --- | --- | --- |
| Offline adapter processing | Seven fixtures per provider, 100 paired repetitions per fixture after 10 warmups. Compare direct processing with production Rosetta adapters. | In-process Gemini SDK fixtures and Groq HTTPX mock responses. Alternate arm order, score eight request and four response field groups, and summarize per-pair timing differences using median and nearest-rank p95. Fixture token counts are synthetic. |
| Offline orchestration | Ten task decisions, 14 evaluator cases, eight convergence scenarios and four performance-routing profiles. | Shared labeled fixtures and controlled baselines. Provider faults, performance histories and holdout outcomes are scripted. |
| Offline retrieval and application | Six labeled queries over 12 passages, ten graph labels, two corrective generation cases and six workflows. | Shared local MiniLM/FAISS index for semantic and hybrid retrieval at rank two. Local graph validation, scripted corrective outputs, and real FastAPI planner routes with disposable SQLite and mocked inference. |
| First live run | Four outbound requests and one successful matched pair. | Operator-reported partial record. Original runner stopped at the first provider error, Gemini MCQ HTTP 503. Individual latency and token values are available, while per-trial rubric scores are unavailable. |
| Latest live run | Twenty planned requests, 11 outbound requests and five successful matched pairs. | Sequential, alternating provider order with identical logical prompts and generation caps for each case. Fixed Gemini and Groq model IDs. One outbound request per trial. Retries and fallback were disabled. |

For the live comparison, a matched pair requires a successful normal-stop response from both providers to the same fixture. Latency measures wall time from the handler call through response normalization and excludes scoring. Token medians use pairs with totals reported on both sides. Structural validity measures compliance with the task rubric. Reference matching checks the final integer answer or the MCQ key, with an unchanged normalized question stem and a unique matching option. Roadmaps receive structural scores only.

The runs are analyzed separately. The fractions explanation is the repeated successful matched case. The area MCQ was also attempted in both runs and formed a complete pair only in the latest run. These case assignments for the first run follow the documented fixed trial order, since its operator summary stores task labels only.

## IEEE-ready experimental results and discussion

**Offline results.** Each Rosetta adapter preserved 8,400/8,400 checked field groups across 700 paired timing trials. Median paired processing overhead was 0.605 ms for Gemini and 0.454 ms for Groq. Task-based routing matched 10/10 labeled decisions versus 8/10 for fixed routing. The evaluator detected 9/9 invalid fixtures and rejected 0/5 valid fixtures. Bounded fallback recovered 5/7 simulated primary failures, including all five eligible cases, versus 0/7 with fallback disabled. Performance-aware routing matched 4/4 scripted decisions versus 2/4 for fixed routing. Semantic and hybrid retrieval tied at macro precision@2 of 0.5833 and recall@2 of 1.0000. Graph validation agreed with 10/10 labels, both scripted correction cases returned valid graphs, and all four workflows expected to complete did so.

**Live results.** The first run recorded three successful responses and one Gemini HTTP 503. Its sole matched explanation had latencies of 8,699.24 ms for Gemini and 728.67 ms for Groq. In the later run, ten responses formed five pairs before a Groq HTTP 400 stopped the run, leaving nine planned requests skipped. The paired-sample latency medians were 1,816.3012 ms for Gemini and 1,083.6119 ms for Groq. The median within-case Gemini-minus-Groq latency difference was 483.9670 ms. The direction varied by case. On the statistics roadmap, Gemini returned sooner and its output failed the branching rule, while Groq's passed. Across the five pairs, structural validity was 4/5 and 5/5, respectively. Both matched all four applicable references. Median provider-reported totals were 252 tokens for Gemini and 697 for Groq.

**Interpretation.** The offline measurements quantify local translation cost, policy execution and fixture-level acceptance. The live measurements establish that both adapters returned usable explanations and MCQs on the observed matched cases. The latest comparison is conditional on both responses succeeding. The rejected geometry request and the skipped Gemini counterpart are recorded outside its denominators. The semantic and hybrid tie establishes equal aggregate scores for this corpus and cutoff. Recall was already at the maximum for both arms.

## Offline inspection of the roadmap errors

The archived Groq geometry attempt recorded `HTTP 400`, `InvalidGenerationResponse`, one outbound request, 3,682.9389 ms, and no returned text or token usage. The corresponding fixture translates locally to a JSON-object request. With HTTPX MockTransport, a synthetic 400 carrying `json_validate_failed` produced the same exception type, and a generic synthetic 400 produced `ProviderError`. The archive omits Groq's native error body and any rejected generation. The provider-side cause remains undetermined.

The stored Gemini statistics roadmap was replayed through the production graph validator offline. It failed with `Roadmap needs a branching learning path`. This was a normal-stop response in the paired live sample, distinct from the Groq HTTP 400 without a normalized response.

## Limitations and threats to validity

- The offline fixtures were selected for implementation coverage. Repeated timings use seven distinct provider fixtures and do not broaden task coverage. Fixture boundaries differ between adapters, and measured timing depends on the machine and load.
- The six retrieval queries share a small corpus with full recall in both arms. The experiment isolates top-two retrieval and omits query rewriting, reranking, and grounded answer generation.
- Only five complete live pairs were observed in the latest run. Early stopping leaves task imbalance and excludes failed and skipped attempts from comparisons. The first run used a different stop policy and repeats a matched case. Connection state, provider load and model version can influence latency. Token definitions and reasoning-token accounting can differ.
- Reference checks cover four short answers or keys. Explanation quality, distractor quality, curriculum quality, learning gains, production reliability and statistical significance remain unevaluated. Fallback evidence comes from mocks. Deployed end-to-end application behavior remains unconfirmed.

## Reproduction and artifacts

From the backend directory, regenerate the consolidated JSON, tables, and publication figures using only the archived inputs and Python's standard library:

```powershell
Set-Location -LiteralPath 'D:\MajorProject\Major-Project-BE(old)\Backend'
python -m evaluation.consolidate_results
```

The generator recomputes the offline and latest live aggregates, verifies they match the archived summaries, verifies the live dataset hash and checks outbound request accounting. It performs no network requests. The [Phase 9C procedure](PHASE_9C.md) documents how the offline measurements were acquired. The [Phase 9D procedure](PHASE_9D.md) documents the manual live protocol. Phase 9E used the existing archives.

| Artifact | Path |
| --- | --- |
| Consolidated machine-readable metrics and provenance hashes | [metrics.json](phase9e_results/metrics.json) |
| Comparative tables with separate live runs | [tables.md](phase9e_results/tables.md) |
| Publication figures in SVG | [Local Rosetta overhead](phase9e_results/fig1_rosetta_overhead.svg), [retrieval tie](phase9e_results/fig2_retrieval_tie.svg), [latest live pairs](phase9e_results/fig3_live_pairs.svg) |
| Raw offline trials | [trials.json](phase9c_results/trials.json) |
| First live run, operator transcription | [first_run_partial.json](phase9d_live/first_run_partial.json) |
| Latest live run, byte-identical archived report | [run_20261216_214503.json](phase9d_live/run_20261216_214503.json) |

The latest report was screened before archival for credential-bearing fields, recognizable key and authorization formats, and unexplained long token strings. The research record contains synthetic prompts and generated responses. The external source and archived report share SHA-256 `40ed4b40ea070a66f023dd553756c53466da97a33a52a18f08b2deb5c6c3ded0`.
