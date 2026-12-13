# CrumbRadar Roadmap

**Goal:** a daily radar that scans seven major AI infrastructure repositories and surfaces the top 3–5 overlooked, high-impact backend/systems issues worth contributing to.

## Phases

| Phase | Name | Scope | Status |
|---|---|---|---|
| 1 | GitHub Actions foundation | Daily cron, manual trigger, Python 3.12 runner, workflow setup | Merged |
| 2 | Discovery & filtering | GitHub GraphQL, seven-repo watchlist, recent/all discovery modes, deterministic filters, existing issue lifecycle refresh, pluggable Jev classifier | PR #2 open |
| 3 | LLM scoring | Weighted 4-dimension rubric, strict JSON output, evidence-based scoring, effort tiers, GPU requirement and red flags | Merged |
| 4 | Consolidation & data pipeline | Combine newly scored candidates with existing issues, refresh lifecycle state, retain closed issues for 7 days, generate `docs/data.json` | PR open |
| 5 | Dashboard | Static HTML/CSS/JS dashboard showing ranked issues, scores, effort, repo, status and explanations | Not started |

## Phase details

### Phase 1 — GitHub Actions
- Daily scheduled scan at 07:30 IST.
- Manual `workflow_dispatch`.
- Python environment and workflow permissions.

### Phase 2 — Discovery & filtering
- Scan the seven selected repositories.
- `recent`: issues created or updated in the last 30 days.
- `all`: all open issues, including older neglected ones.
- Hard filters: assigned, locked, open linked PR, merged closing PR.
- Refresh previously discovered issues every run.
- Optional Jev one-shot classifier, advisory only; disabled by default.

### Phase 3 — LLM scoring

Score each candidate on four dimensions:

| Dimension | Weight |
|---|---|
| Backend & Systems Fit | 35% |
| Actionability & Repro Clarity | 25% |
| War Dogs Signal | 20% |
| Mergeability & Scope | 20% |

- Surface only scores ≥75 and backend fit ≥6.
- Classify effort as `warm-up`, `systems`, or `skip`.
- Include why it's a crumb, GPU requirements and red flags.
- Score only newly discovered eligible issues.

### Phase 4 — Consolidation
- Merge new scores with previously discovered issues.
- Refresh open/closed/assigned/linked-PR state.
- Remove issues from dashboard output after 7 days closed.
- Generate `docs/data.json`.
- No generated data committed to Git.

### Phase 5 — Dashboard
- Static vanilla HTML, CSS and JavaScript.
- Ranked candidate list.
- Score breakdown and issue explanations.
- Repository, effort tier and lifecycle status.
- Reads generated `data.json`.

## Final architecture

```
GitHub Actions — Daily / Manual
  → Phase 2: GitHub GraphQL Discovery + Filters
  → Phase 3: LLM Scoring
  → Phase 4: Consolidation + data.json
  → Phase 5: GitHub Pages Dashboard
```

## Target repositories

Pipecat, Smart Turn, LiveKit Agents, vLLM, llm-d KV Cache, llm-d Router and LMCache.

Exact `owner/name` slugs still need confirming before `config/repos.yaml` can be filled.

## Next step

Merge Phase 4 (consolidation + state persistence), then build the Phase 5 dashboard and enable Pages deployment.

## Guiding principle

Keep CrumbRadar small. The actual value is finding and fixing meaningful upstream issues — not building an elaborate issue-tracking platform.
