# CrumbRadar

**Live dashboard:** https://agrek11.github.io/crumb-radar/

[![Unit tests](https://github.com/Agrek11/crumb-radar/actions/workflows/crumb-radar.yml/badge.svg)](https://github.com/Agrek11/crumb-radar/actions/workflows/crumb-radar.yml)

CrumbRadar is a small Python tool that scans a curated watchlist of AI-infrastructure repositories every day for overlooked, high-impact engineering issues. It filters out the obvious noise, scores what remains with an LLM, and publishes the shortlist to a static dashboard.

The goal is not to track every issue. It is to find the few bugs and rough edges that are real, reproducible, and worth an engineer's afternoon.

## Overview

AI-infrastructure repos move fast. High-signal issues — a leaked async task, a bad retry path, a broken shutdown sequence — often sit unassigned for weeks because nobody has time to triage them. CrumbRadar does that first pass automatically:

- **Discover** open issues from GitHub GraphQL.
- **Exclude** the ones that are already being handled.
- **Score** the rest on backend fit, reproducibility, neglected impact, and mergeability.
- **Consolidate** results into one durable state file and a dashboard payload.
- **Publish** a ranked, static dashboard to GitHub Pages.

Everything runs in GitHub Actions. There is no database, no server, and no generated data committed to Git.

## Design

### Architecture

```mermaid
flowchart LR
    C[config/repos.yaml] --> S[scan.py<br/>GraphQL discovery]
    S --> F{Deterministic<br/>filters}
    F -- excluded --> L[Lifecycle + exclusions]
    F -- eligible --> P[score.py<br/>LLM scoring]
    P -->|strict validation| K[consolidate.py]
    L --> K
    K --> ST[(state.json)]
    K --> D[docs/data.json]
    D --> UI[Static dashboard]
    UI --> PS[GitHub Pages]
    ST -. cache / deployed fallback .-> S
```

### Pipeline

| Stage | Responsibility |
|---|---|
| `scan.py` | Reads the watchlist, discovers open issues, applies hard exclusions, refreshes previously seen issues, retries GitHub rate limits. |
| `score.py` | Scores eligible issues through an OpenAI-compatible adapter, validates the output strictly, and retries pending issues. |
| `consolidate.py` | Merges discovery, scores, and prior state; tracks lifecycle; enforces retention and the state cap; writes dashboard data. |
| `docs/` | Static vanilla HTML/CSS/JS dashboard. Reads `data.json`; no backend or secrets. |
| Actions | Runs tests, preflights scoring, executes the pipeline, persists state, deploys Pages. |

### Deterministic filters first

An issue is excluded before any model call when it is:

- assigned,
- locked,
- linked to an open pull request, or
- resolved by a merged pull request.

Soft signals are retained, not used to discard: age since last update, comment count, short body, `help wanted`, and `good first issue`.

Closed issues are not discovered as new candidates. Closed, unmerged PRs do not exclude an issue.

### Scoring

Four dimensions, each scored 0–10:

| Dimension | Weight | What it captures |
|---|---|---|
| Backend & Systems Fit | 35% | Runtime, concurrency, networking, storage, lifecycle bugs. |
| Actionability & Repro Clarity | 25% | Clear reproduction, expected behaviour, and a realistic fix. |
| War Dogs Signal | 20% | Quiet production pain that maintainers have not prioritized. |
| Mergeability & Scope | 20% | Contained change, plausible tests, likely acceptance. |

```
total = 3.5 × backend + 2.5 × actionability + 2.0 × war_dogs + 2.0 × mergeability
```

An issue surfaces only when **total ≥ 75** and **backend fit ≥ 6**. The total is always computed in code, never trusted from the model.

Each score also records:

- an effort tier: `warm-up` (hours), `systems` (days), or `skip`;
- `why_crumb`, `needs_gpu` (independent of effort), `gpu_notes`, and `red_flags`;
- per-dimension rationale and verbatim evidence from the issue.

Evidence is checked against the source text. Harmless model formatting drift — added punctuation, dropped markdown or list markers, or an ellipsis — is repaired to an exact source slice; paraphrases are still rejected.

Near-misses stay in state with `surfaced: false` but do not appear on the dashboard.

### Cost control

New scoring is capped at **20 issues per run** by default. Issues beyond the cap remain in state and are picked up on later runs, so a busy backfill day cannot produce an unbounded model bill. Already-scored issues do not consume the cap, and failed scores are retried first. The cap is applied fairly across repositories: candidates are selected round-robin instead of letting the first repo consume the whole budget.

```yaml
scoring:
  max_new_issues_per_run: 20   # 0 = unlimited
  max_retry_issues_per_run: 10
  max_retry_runs: 5
```

### State and lifecycle

One `state.json` is the pipeline's memory:

- New issues get `first_seen`; refreshes preserve it.
- Lifecycle status: `open`, `closed`, `assigned`, `locked`, `linked_pr`, `merged_pr`, `missing`.
- Closed or otherwise terminal issues are removed 7 days after they close. Open issues never expire.
- State is capped at 2,000 issues; terminal issues are evicted first.
- A scoring error never overwrites a previous good score.

In CI, state is restored from the Actions cache (`state-` prefix), then from the deployed `state.json`, then starts empty. Updated state is saved under `state-${{ github.run_id }}`.

### Resilience

- **Preflight:** when the watchlist is non-empty, `score.py --check` validates config, key, and endpoint reachability before discovery. Failures abort early instead of publishing an empty dashboard.
- **Fail open:** a provider error never drops an issue. Failed scores are stored and retried on later runs.
- **Bounded retries:** 10 pending issues per run, 5 runs total, configurable. Failed scores are retried before never-scored backlog.
- **Spend cap:** at most 20 new issues are scored per run by default; overflow waits for later runs.
- **Honest dashboard:** an **Awaiting score** metric is visible when scoring is behind.

## Quick start

Requires Python 3.12+ and a GitHub token that can read the watched repositories.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

export GITHUB_TOKEN=...

# 1. Discover eligible issues
python scan.py --mode recent          # or: --mode all

# 2. Score them (fake works without a network or API key)
python score.py --provider fake
# or:
python score.py --provider openai_compatible --model gpt-4.1-mini

# 3. Merge state and dashboard data
python consolidate.py --state state.json --data docs/data.json

# 4. Preview the dashboard
python3 -m http.server 8000 --directory docs
```

Then open http://localhost:8000.

Generated files (`build/`, `state.json`, `docs/data.json`, `docs/state.json`) are gitignored.

## Configuration

Everything lives in `config/repos.yaml`.

```yaml
repositories:
  - owner/name
  - repo: owner/other
    description: One line on what the project does and why it matters.

scoring:
  enabled: true
  provider: openai_compatible
  options:
    model: gpt-4.1-mini
    base_url: https://api.openai.com/v1
    max_body_chars: 6000
    timeout_seconds: 60
  max_new_issues_per_run: 20
  max_retry_issues_per_run: 10
  max_retry_runs: 5
```

The watchlist ships empty on purpose. An empty list is a safe no-op, so the scheduled workflow never scans provisional repositories.

### Providers

The scorer uses only the standard library and works with any OpenAI-compatible endpoint: OpenAI, OpenRouter, Groq, Together, Ollama, vLLM, and the Anthropic/Gemini compatibility endpoints.

Free and low-cost options:

```yaml
# OpenRouter free tier (rate-limited: 20 req/min, 50 req/day under 10 credits)
scoring:
  options:
    model: google/gemma-4-31b-it:free
    base_url: https://openrouter.ai/api/v1

# Gemini OpenAI-compatible endpoint
scoring:
  options:
    model: gemini-2.5-flash
    base_url: https://generativelanguage.googleapis.com/v1beta/openai/
```

A new provider only needs an `IssueScorer.score()` implementation and a factory registered in `scoring/__init__.py`.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `GITHUB_TOKEN` | For scans | GitHub GraphQL access. |
| `CRUMB_SCORER_API_KEY` | For scoring | Key for the configured provider. |
| `TYPESAFE_API_KEY` | Optional | Enables the dormant Jev classifier. |

### Optional classifier

The Jev one-shot classifier is advisory and disabled by default. It runs after deterministic filters and labels issues `relevant`, `noise`, or `uncertain`; it never changes eligibility. Its SDK is optional:

```bash
python -m pip install -r requirements-classifier.txt
```

## Dashboard

**Live:** https://agrek11.github.io/crumb-radar/

The dashboard is plain HTML, CSS, and JavaScript:

- Ranked list of surfaced issues with score, War Dogs, status, GPU flag, and last-seen time.
- Score color tiers: 90+ mint, 80–89 blue, 75–79 amber, below 75 muted.
- Clickable issue and repo links; rows expand to show the full evidence panel.
- The panel includes the `why_crumb` summary, four dimension cards with rationale and quoted evidence, effort definition, GPU notes, dates, red flags, and a direct issue link.
- Search, repo/status/effort/GPU filters, sortable columns, and 10-row pagination run entirely in the browser.
- Overview metrics: qualified issues, repos watched, new this week, awaiting score, last scan.

To publish your own copy, enable **Settings → Pages → Source: GitHub Actions**. Each scheduled or manual run uploads `docs/` as the Pages artifact.

## Automation

The workflow (`.github/workflows/crumb-radar.yml`) runs:

- **Tests** on pushes to `main` and pull requests touching code, config, docs, or dependencies.
- **Full pipeline** on the daily schedule (07:30 IST / 02:00 UTC) and manual dispatch:
  1. preflight scoring,
  2. restore state,
  3. discovery,
  4. scoring,
  5. consolidation,
  6. state cache save,
  7. Pages deployment.

Pull requests never scan live repositories.

## Project layout

```
crumb-radar/
├── scan.py                  # discovery, filters, lifecycle refresh
├── score.py                 # scoring CLI, preflight, retries
├── consolidate.py           # state merge, retention, dashboard data
├── classifiers/             # optional one-shot classifier adapters
├── scoring/
│   ├── base.py              # scorer contract and fingerprints
│   ├── rubric.py            # prompt and rubric
│   ├── validation.py        # strict response validation
│   └── providers/           # OpenAI-compatible adapter
├── config/repos.yaml        # watchlist and scoring configuration
├── docs/                    # static dashboard (deployed to Pages)
├── design/                  # dashboard design references
├── tests/                   # unittest suites
└── .github/workflows/       # CI and daily deployment
```

## Contributing

Contributions that keep the tool small are welcome.

Good places to start:

- confirm and add the target repository slugs in `config/repos.yaml`;
- add a scorer adapter for another provider;
- improve rubric wording or validation;
- add tests for lifecycle, retention, or retry edge cases;
- polish the dashboard without adding a framework.

Before opening a pull request:

```bash
python -m unittest discover -s tests -v
```

Conventions:

- Python 3.12, standard library first; only `PyYAML` is required.
- Keep provider SDKs optional and lazily imported.
- Deterministic filters decide eligibility; model output is advisory.
- Fail open on provider errors; never drop an issue because a model failed.
- Do not commit generated state, build output, or dashboard data.
- Keep the project small — scope creep is the main risk.

## License

MIT. See [LICENSE](LICENSE).
