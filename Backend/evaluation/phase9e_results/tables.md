# Consolidated experimental tables

## Phase 9C offline and mocked evaluation

### Native versus Rosetta processing with mocked provider responses

| Adapter | Trials per path | Direct fidelity | Rosetta fidelity | Direct median (ms) | Rosetta median (ms) | Paired overhead median (ms) | Paired overhead p95 (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Gemini | 700 | 8400/8400 | 8400/8400 | 0.1986 | 0.8198 | 0.6049 | 0.9360 |
| Groq | 700 | 8400/8400 | 8400/8400 | 0.5250 | 1.0223 | 0.4544 | 0.9512 |

### Routing, evaluation and fallback

| Endpoint | Comparison | Baseline | Variant |
| --- | --- | --- | --- |
| Task routing correctness | fixed → task_based | 8/10 | 10/10 |
| Invalid-response detection | disabled → enabled | 0/9 | 9/9 |
| False acceptance | disabled → enabled | 9/9 | 0/9 |
| False rejection | disabled → enabled | 0/5 | 0/5 |
| Validity among accepted structured responses | disabled → enabled | 2/8 | 2/2 |
| Recovery among simulated primary failures | disabled → enabled | 0/7 | 5/7 |
| Recovery among eligible simulated failures | disabled → enabled | 0/5 | 5/5 |
| Performance routing correctness | fixed → performance_aware | 2/4 | 4/4 |
| Simulated holdout success | fixed → performance_aware | 3/4 | 4/4 |

### Local labeled retrieval

| Method | Queries | Macro precision@2 | Macro recall@2 |
| --- | --- | --- | --- |
| Semantic | 6 | 0.5833 | 1.0000 |
| Hybrid | 6 | 0.5833 | 1.0000 |

### Graph validation and SQLite planner workflows

| Endpoint | Observed |
| --- | --- |
| Graph labels correctly classified | 10/10 |
| Scripted corrective graphs accepted | 2/2 |
| Planner outcomes matching expected kind and status | 6/6 |
| Planner cases completed among those expected to complete | 4/4 |
| Planner cases completed overall | 4/6 |

## Phase 9D first live run, operator-reported partial record

| Order | Provider | Task | Outcome or HTTP status | Latency (ms) | Reported total tokens |
| --- | --- | --- | --- | --- | --- |
| 1 | Gemini | explanation | successful | 8699.24 | 136 |
| 2 | Groq | explanation | successful | 728.67 | 349 |
| 3 | Groq | mcq | successful | 1126.40 | 505 |
| 4 | Gemini | mcq | 503 | — | — |

Only the explanation was a complete pair. The Groq MCQ was an individual observation.

## Phase 9D.1 latest live run

The run sent 11 requests and stopped after one Groq HTTP 400. Latency and token medians use only the five complete pairs.

| Provider | Successful | Failed | Skipped | Pairs | Median latency (ms) | Median reported tokens | Structurally valid | Reference matches |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Gemini | 5 | 0 | 5 | 5 | 1816.3012 | 252 | 4/5 | 4/4 |
| Groq | 5 | 1 | 4 | 5 | 1083.6119 | 697 | 5/5 | 4/4 |

| Matched case | Gemini latency (ms) | Groq latency (ms) | Gemini reported tokens | Groq reported tokens |
| --- | --- | --- | --- | --- |
| explain-fractions | 1187.4104 | 1063.6159 | 137 | 426 |
| mcq-area | 2415.6035 | 1100.7684 | 252 | 697 |
| roadmap-statistics | 2337.2577 | 2897.8701 | 860 | 2506 |
| explain-binary | 941.8678 | 457.9008 | 173 | 351 |
| mcq-energy | 1816.3012 | 1083.6119 | 270 | 881 |

The first run and latest run were analyzed separately. The fractions explanation is a repeated matched case. The area MCQ was also attempted in both runs and paired successfully only in the latest run.
