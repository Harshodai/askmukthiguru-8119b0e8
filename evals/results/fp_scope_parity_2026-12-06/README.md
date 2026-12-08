# First-person scope parity (OPEN-ENG-14), 2026-12-07

Real local Qdrant, read-only, 205 synthetic gold questions, top 16 parents, same production
retrieval code path (`FirstPersonContextStore.retrieve`). Script:
`backend/scripts/ops/fp_scope_parity_check.py` (root copy byte-identical).

| run | what it compares | v13_shadow hydrated / raw diffs | v12_shadow hydrated / raw diffs | top-1 differs |
|---|---|---|---|---|
| ANN (this dir) | scoped vs scope-stripped | 3 / 20 | 2 / 19 | 0 of 410 |
| `_exact` | same, brute-force search both sides | 1 / 15 | 0 / 12 | 0 of 410 |
| `_control` | scope-stripped vs scope-stripped (noise floor) | 2 / 18 | 3 / 20 | 0 of 410 |

Exact counts: the scope filter admits every point (v13: 4,560 with no tenant + 170 with
tenant `oneness`/corpus `askmukthiguru` = 4,730 total; v12: 4,086 with no tenant = total).

Reading: the scoped run differs from the unscoped run no more than two unscoped runs differ
from each other, and the top-ranked parent is identical for every question. The residual
differences are run-to-run nondeterminism in fusion/group ties, not the G8 filter.
Not identical lists: up to 3 of 410 question-collection pairs change order within the top 3.
