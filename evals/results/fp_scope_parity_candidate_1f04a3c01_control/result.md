# First-person scope parity (real Qdrant, read-only)

205 questions from gold_set_v1 (synthetic), top 16 parents, scoped vs scope-filter-stripped, same code path.

| collection | frozen | q with results | hydrated mismatches | raw group mismatches | total | tenant empty | tenant set |
|---|---|---|---|---|---|---|---|
| first_person_v13_shadow | True | 205 | 3 | 18 | 4730 | 4560 | 170 |
| first_person_v12_shadow | True | 205 | 2 | 17 | 4086 | 4086 | 0 |
