# Write-knob tier comparison (athenaeum#1139)

_Generated 2027-01-01T09:43:54.246256+00:00_

| model | case | kind | entity | pass | input_tok | output_tok | cost_usd | wall_clock_s | detail |
|---|---|---|---|---|---|---|---|---|---|
| claude-sonnet-5 | simple_create_single_person | simple_create | Dana Whitfield | FAIL | 1 | 1 | 0.0000 | 0.001 | missing expected substring 'Dana' |
| claude-sonnet-5 | multi_entity_create_person_and_project | multi_entity_create | Marcus Oyelaran | FAIL | 1 | 1 | 0.0000 | 0.000 | missing expected substring 'Marcus' |
| claude-sonnet-5 | multi_entity_create_person_and_project | multi_entity_create | Beacon Compliance Review | FAIL | 1 | 1 | 0.0000 | 0.000 | missing expected substring 'Beacon' |
| claude-sonnet-5 | merge_small_page_new_fact | merge_small | merge_small_page_new_fact | PASS | 1 | 1 | 0.0000 | 0.000 | ok |
| claude-sonnet-5 | merge_large_page_preserve_content | merge_large | merge_large_page_preserve_content | PASS | 1 | 1 | 0.0000 | 0.001 | ok |
| claude-haiku-4-5 | simple_create_single_person | simple_create | Dana Whitfield | FAIL | 1 | 1 | 0.0000 | 0.002 | missing expected substring 'Dana' |
| claude-haiku-4-5 | multi_entity_create_person_and_project | multi_entity_create | Marcus Oyelaran | FAIL | 1 | 1 | 0.0000 | 0.001 | missing expected substring 'Marcus' |
| claude-haiku-4-5 | multi_entity_create_person_and_project | multi_entity_create | Beacon Compliance Review | FAIL | 1 | 1 | 0.0000 | 0.001 | missing expected substring 'Beacon' |
| claude-haiku-4-5 | merge_small_page_new_fact | merge_small | merge_small_page_new_fact | PASS | 1 | 1 | 0.0000 | 0.000 | ok |
| claude-haiku-4-5 | merge_large_page_preserve_content | merge_large | merge_large_page_preserve_content | PASS | 1 | 1 | 0.0000 | 0.001 | ok |

## Per-model summary

| model | cases | passed | total_input_tok | total_output_tok | total_cost_usd | avg_wall_clock_s |
|---|---|---|---|---|---|---|
| claude-sonnet-5 | 5 | 2/5 | 5 | 5 | 0.0001 | 0.001 |
| claude-haiku-4-5 | 5 | 2/5 | 5 | 5 | 0.0000 | 0.001 |
