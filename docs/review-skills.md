# Review skills

The review skills in [you-got-skills](https://github.com/bhatti/you-got-skills) (`ygs-code-review`, `ygs-review-pr`, `ygs-review-deep`, `ygs-review-architecture`, `ygs-sre-review`, `ygs-pr-risk`) share one review core under `skills/shared/`. This repo runs them (`scripts/review`, `scripts/analyze`, `scripts/mq`) and consumes their output.

## Severity: P1, P2, P3

One scale everywhere. P1 blocks merge; P2 is a real defect or maintenance risk; P3 is optional. A claim that was not proven is a `QUESTION`, never a severity. Confidence (HIGH, MEDIUM, LOW) is a separate field.

`scripts/common/severity.py` is the only place that counts findings: `count_findings` returns `{p1, p2, p3, questions, total, major}`, where `major` is P1 only. An unknown severity raises `ValueError`; nothing maps old names. Gate results use `has_p1_findings`, `p1_count`, `p2_count`.

## The review core

| Shared file | Rule it holds |
|-------------|---------------|
| `review-scaffold.md` | stance, finding format with `file:line at head <sha7>`, verdict |
| `review-signal-rules.md` | what is never reported (pre-existing, linter-caught, style, speculative) |
| `review-proof.md` | pin SHAs, reproduce or it is a Question, steelman, benchmark runs, claim ledger |
| `review-intent.md` | ticket, acceptance criteria and design docs before the diff |
| `review-synthesis.md` | discard log `reports/findings_discarded.md`, adjacent issues (`in_pr: false`) |
| `review-env-matrix.md` | modes, scale, concurrency, failure cases |
| `review-feedback-loop.md` | human dispositions recorded in `review-knowledge` |
| `findings-schema.md` | the `findings.json` schema read by `post_findings.py` and `gate_check.py` |

Skills pull these in with ``Read `…/shared/x.md` ``; only that form is inlined into headless prompts (`scripts/common/skills.py`). `tests/test_ygs_skill_library.py` checks this for every skill, along with the size budget, README registration and the single severity scale.

## Outputs

`reports/review.md` (the review, posted only when allowed), `findings.json` (including adjacent issues that are not in the PR), `reports/findings_discarded.md` (what was dropped and why). Findings on files outside the PR cannot be inline comments; the poster lists them separately.

## Tests

`tests/test_severity.py`, `tests/test_review_*.py`, `tests/test_ygs_skill_library.py`; pod test `review-skill-loading` (`tests/test_pod_functional.py`). Evals: `tests/skill_evals/ygs-code-review.md` (scenario files only; no runner exists yet).

See also [PR metrics](pr-metrics.md), [QA and flaky-test skills](qa-and-flaky-skills.md), [Guard rail](guard.md).
