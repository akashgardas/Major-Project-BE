# Phase 9C measured offline results

Python 3.11.9. 2902 recorded trial rows. Zero live provider requests.

Wall time is median / nearest-rank p95 in milliseconds. Each table reports its own sample sizes.

## Provider Processing

| Arm | trial count | latency ms | fidelity | compatible | request ms | normalization ms | paired overhead latency ms | paired overhead request ms | paired overhead normalization ms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gemini direct | 700 | 0.1986 / 0.2728 | 8400/8400 (100.0%) | 700/700 (100.0%) | 0.0808 / 0.1103 | 0.0062 / 0.0089 | — | — | — |
| gemini rosetta | 700 | 0.8198 / 1.1723 | 8400/8400 (100.0%) | 700/700 (100.0%) | 0.4016 / 0.5966 | 0.2860 / 0.4046 | 0.6049 / 0.9360 | 0.3153 / 0.5024 | 0.2786 / 0.3960 |
| groq direct | 700 | 0.5250 / 0.9110 | 8400/8400 (100.0%) | 700/700 (100.0%) | 0.2314 / 0.3901 | 0.1589 / 0.2828 | — | — | — |
| groq rosetta | 700 | 1.0223 / 1.6820 | 8400/8400 (100.0%) | 700/700 (100.0%) | 0.4583 / 0.7506 | 0.4127 / 0.7074 | 0.4544 / 0.9512 | 0.2073 / 0.4587 | 0.2301 / 0.4859 |

## Task Routing

| Arm | trial count | latency ms | correctness |
| --- | --- | --- | --- |
| fixed | 10 | 0.0204 / 0.0512 | 8/10 (80.0%) |
| task_based | 10 | 0.0157 / 0.0418 | 10/10 (100.0%) |

## Evaluator

| Arm | trial count | latency ms | detection | false acceptance | false rejection | accepted structured validity |
| --- | --- | --- | --- | --- | --- | --- |
| disabled | 14 | 0.0009 / 0.0015 | 0/9 (0.0%) | 9/9 (100.0%) | 0/5 (0.0%) | 2/8 (25.0%) |
| enabled | 14 | 0.0396 / 0.7803 | 9/9 (100.0%) | 0/9 (0.0%) | 0/5 (0.0%) | 2/2 (100.0%) |

## Fallback

| Arm | trial count | latency ms | completion | recovery | recoverable only |
| --- | --- | --- | --- | --- | --- |
| disabled | 8 | 3.8113 / 305.9892 | 1/8 (12.5%) | 0/7 (0.0%) | 0/5 (0.0%) |
| enabled | 8 | 102.7740 / 111.9261 | 6/8 (75.0%) | 5/7 (71.4%) | 5/5 (100.0%) |

## Performance Routing

| Arm | trial count | latency ms | correctness | simulated holdout success | simulated mean latency ms |
| --- | --- | --- | --- | --- | --- |
| fixed | 4 | 0.0208 / 0.0320 | 2/4 (50.0%) | 3/4 (75.0%) | 10.2500 |
| performance_aware | 4 | 0.0417 / 0.0638 | 4/4 (100.0%) | 4/4 (100.0%) | 8.7500 |

## Retrieval

| Arm | trial count | latency ms | precision | recall |
| --- | --- | --- | --- | --- |
| semantic | 6 | 25.3055 / 30.0444 | 0.5833 | 1.0000 |
| hybrid | 6 | 24.6570 / 28.8206 | 0.5833 | 1.0000 |

## Roadmap Validation

| Arm | trial count | latency ms | correctness | valid acceptance | invalid detection |
| --- | --- | --- | --- | --- | --- |
| validator | 10 | 0.1086 / 0.9519 | 10/10 (100.0%) | 2/2 (100.0%) | 8/8 (100.0%) |

## Roadmap Generation

| Arm | trial count | latency ms | structural validity | context |
| --- | --- | --- | --- | --- |
| corrective_generation | 2 | 1.5341 / 1.8356 | 2/2 (100.0%) | 2/2 (100.0%) |

## Workflow

| Arm | trial count | latency ms | completion | expected completion | correct outcome |
| --- | --- | --- | --- | --- | --- |
| planner | 6 | 179.3166 / 301.9175 | 4/6 (66.7%) | 4/4 (100.0%) | 6/6 (100.0%) |

Provider token fields are synthetic payload values. Each successful paired trial records the fixture's 36 prompt, 24 completion, 60 total and 3 reasoning tokens. Live token consumption was unmeasured.
