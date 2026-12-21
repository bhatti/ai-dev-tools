# Dashboard reports

Reports that answer "how is the work progressing" share one look and one set of computed signals. The tools compute every number; the model only writes the narrative around them (`you-got-skills/skills/shared/progress-signals.md`).

## Pieces

| Module | Role |
|--------|------|
| `scripts/common/dashboard/theme.py` | The one stylesheet (light and dark, no JavaScript: reports are served under `script-src 'none'`) and the page shell `page(title, body, subtitle)` |
| `scripts/common/dashboard/components.py` | Pure, escaping HTML components: `card`, `stat_tiles`, `table`, `link` (PR/ticket title as hover text), `pill`, `countdown`, `ci_dots`, `stage_tracker`, `heatgrid`, `feed`, `safe_url`. Unknown values render `—`, never 0 |
| `scripts/common/progress/stages.py` | Ticket stage (Planned → In progress → PR open → In review → Done) from the lane and the PR that names the ticket key; `needs_review_rows` (longest waiting first, approvals unknown stay unknown) |
| `scripts/common/progress/deadlines.py` | Open tickets with a due date, soonest first, with a days-left/overdue pill; `DEADLINE_LABELS="Vulnerability:vuln,CFD:cfd"` names the label kinds |
| `scripts/common/progress/insights.py` | Weekly grid (merged, approved, reviewed, authored, bugs) Mon..Fri plus Week and Last week; future days and unavailable sources are `—` |
| `scripts/common/progress/activity.py` | Activity feed (PR comments, approvals, merges); bots are labelled `(bot)` |
| `scripts/common/progress/events.py` | Collects the events from Bitbucket/GitHub and Jira bugs; a failed source is unavailable (`—`), never 0. `INSIGHTS=off` skips it |
| `scripts/common/scope.py` | `--me`: resolve the requester and narrow the signals; `describe` is the scope line shown in the report and the Slack message |

## Standup

`scripts/standup/render_html.py` renders `signals.json` through the kit: headline counts (open tickets, blocked, silent, open PRs, PRs waiting over 2d), board status per lane, the stage tracker, the needs-review queue, points by person, then the brief and risk report. Bitbucket's PR list returns neither CI state nor approvals, so those show `—` there; GitHub shows both.

Every report built with `report_renderer.render_simple_html` (open-prs, pr-audit, code-audit, pr-risk, review, sprint-ready, the PR queue) uses the same stylesheet through `theme.document`; the mq risk heatmap is built from kit cards and zone classes (`cell-ok/warn/danger/bad`).

`prs` scope: the PRs Jira's dev-status links to the sprint's tickets, plus open Bitbucket PRs whose title or branch names a sprint ticket (bot PRs have no dev-status link), and, only with `--reviewing` (Jira/Bitbucket), the requester's review PRs: open, non-draft, listed reviewer, updated in the last 14 days (`REVIEW_RECENT_DAYS`), outside the sprint too; a run with no Slack user, e.g. cron, adds none. Without the window it was 282 PRs, nearly all PRs a bot had added the whole team to; Bitbucket's own dashboard rule is not exposed by the API, so this is a heuristic. Bitbucket is queried on the server (`q=`), because a busy repo has far more open PRs than the 250 its plain listing returns; The Slack post shows at most 50 blocks (the most urgent groups first) and says how many were left out; the report has all of them.

Limits: insights read only the most recently updated PRs and bugs (the report says `Partial` when it hit the cap); the Bitbucket PR list has no CI or approvals, so those are `—`; GitHub paths are covered by fixtures, not by a live run.

## `--me` (team by default)

```
@bot standup            # whole team
@bot standup --me       # only your tickets, and PRs you wrote or were asked to review
@bot prs                # the sprint's PRs
@bot prs --reviewing    # + your review PRs (listed reviewer, non-draft, active in the last 14 days)
@bot prs --me           # of the listed PRs, only the ones you wrote or review
```

`--me` applies to `standup` and `prs`. `pr-audit` keeps its own `--team`/`--reviewers`; `mq`, `pr-risk`, `review` and `code-audit` work on one repo or one PR, so there is nothing to narrow.

- The route passes the Slack text through (`pass_through_args`, `id_var: RawArgs`); the gather task gets it as `SLACK_MESSAGE` and the requester as `SLACK_USER_TAG`.
- Jira: the Slack user's e-mail is matched to a Jira account (`jira_api.resolve_user`: exact e-mail, or the only candidate; never a guess among several). With no Slack user (an API run) the credentials' own account is used. A Slack name that is not an e-mail cannot be looked up.
- GitHub: the account of the token (`gh api user`).
- If the person cannot be found, the report stays team-wide and says so (`--me could not be resolved to your account, so this is the whole team.`). Cron runs have no text and report on the whole team.
- The scope is named at the top of the HTML report and the Slack message (`Scope: <name> only (--me)`).

## Adding a signal

Compute it in `scripts/common/progress/`, render it with components from the kit, document it in `shared/progress-signals.md`, and add a test with expected values taken from the rule, not from the implementation.
