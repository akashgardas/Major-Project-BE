# Phase 9D controlled live provider evaluation

The first manual run stopped after four outbound requests under the original stop-on-error policy. The [separate partial live record](phase9d_live/first_run_partial.json) transcribes the operator's reported measurements. The original runner report and per-trial scoring were unavailable.

| Provider | Task | Outcome | Latency (ms) | Total tokens |
| --- | --- | --- | ---: | ---: |
| Gemini | Explanation | Successful | 8,699.24 | 136 |
| Groq | Explanation | Successful | 728.67 | 349 |
| Groq | MCQ | Successful | 1,126.40 | 505 |
| Gemini | MCQ | HTTP 503 | — | — |

The explanation is the only successful pair in this partial run. The Groq MCQ remains an individual result. The 2,902 Phase 9C offline trials remain separate.

## Manual execution in Windows PowerShell 5.1 or PowerShell 7

Use the project's backend Python environment. Verify in the provider consoles that the dedicated Gemini Developer API key belongs to a Free Tier project with billing disabled and that the dedicated Groq key belongs to a Free Plan organization. Gemini `gemini-3.5-flash-lite` and Groq `openai/gpt-oss-20b` are listed on their providers' free tiers. The script cannot infer account billing from a key. [Gemini pricing](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite), [Groq Free Plan limits](https://console.groq.com/docs/rate-limits)

```powershell
Set-Location -LiteralPath 'D:\MajorProject\Major-Project-BE(old)\Backend'
python -m evaluation.run_live

$phase9dReport = Join-Path $env:TEMP ('learnsphere-phase9d1-live-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json')
python -m evaluation.run_live --enable-live --confirm-free-tier --prompt-keys --budget 20 --output "$phase9dReport"
if (Test-Path -LiteralPath $phase9dReport) {
    Get-Content -LiteralPath $phase9dReport -Raw -Encoding UTF8
}
```

The first invocation prints the disabled state and sends zero requests. Run the second command in an interactive console. Python `getpass` reads each key without echo and aborts if hidden input is unavailable. Keys stay in the Python process and do not appear on the command line, in PowerShell history, or in the report. Use a new path for each run. The runner writes UTF-8 JSON, and `Get-Content -Encoding UTF8` reads it explicitly in either PowerShell version.

## Procedure and budget

- Ten [synthetic fixtures](live_cases.json) cover four short explanations, three one-item MCQ sets and three personalized roadmaps. Both providers receive the same logical requests, with temperature 0.2 and output caps of 512, 768 and 3,000 tokens respectively. Provider order alternates by case. Calls are sequential and use the production Rosetta adapter for each provider.
- The shared cap stays at 20 combined outbound requests per invocation and one per trial. An even budget from 6 through 20 runs a prefix of matched cases. The first six requests cover all three tasks. The runner uses fixed HTTPS endpoints and model IDs with retries, redirects, and fallback disabled. HTTP 500, 502, 503, 504 and timeouts consume the attempted slot, and execution proceeds to the next scheduled trial. Quota, authentication, permission, billing and unexpected failures stop both providers. Explicit fatal provider error codes take priority over generic server errors.
- The report separates successful normal-stop responses, failed attempts, skipped slots and paired case IDs. Skips distinguish cases outside the requested budget from cases left unrun after a stop. Comparative latency, structure and factual checks use only the same case answered successfully by both providers. Comparative token medians additionally require both providers to report total tokens for that case. Individual rows keep unmatched attempts, error categories and available usage.
- Wall-clock latency runs from the handler call through Rosetta normalization. Local scoring runs afterward. The transport timeout is 30 seconds. The report saves public synthetic response text for scoring audit and redacts either API key if a response contains it. Provider error text is excluded.

## Evaluation criteria

| Task | Structural criterion | Reference criterion |
| --- | --- | --- |
| Explanation | Normal stop, integer answer line and a nonempty labeled explanation | Exact match to the independently labeled integer |
| MCQ | Normal stop and the production MCQ validator accepts one easy question with four distinct options | The normalized stem matches the fixture, the reference integer occurs exactly once, and the key points to it |
| Roadmap | Normal stop and the production curriculum graph validator accepts schema, containment, ordering, prerequisites and reachability | None. Inspect objective and weak-concept alignment separately as qualitative evidence. |

This sample assesses adapter interoperability and bounded-format output on a small, fixed fixture set. The factual score covers reference answers and keys. Explanations, distractor quality, roadmap pedagogy and learner outcomes need separate evaluation. End-to-end timings include service load, network, initial connections and model differences. Token reporting may differ between providers. A billing or quota stop can leave a nonrepresentative set of complete pairs.

All 24 Phase 9D.1 tests passed with mock transports. They cover transient continuation, fatal errors, budget accounting, paired metrics, UTF-8 and credential handling. No live inference was run during this update.
