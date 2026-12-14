# CrumbRadar — agent context

Daily radar for overlooked, high-impact AI-infrastructure issues worth contributing to. See `docs/ROADMAP.md` for phases and scope.

## Current state

- Phases 1–5 are merged on `main` (discovery, filters, lifecycle refresh, optional classifier, scoring, consolidation, dashboard, Pages deployment).
- Phase 6 is merged: scoring preflight, bounded pending-score retries, awaiting-score metric.
- The dashboard deploys to `https://agrek11.github.io/crumb-radar/` from the Actions artifact; `docs/state.json` is published as the state restore fallback.
- `config/repos.yaml` watchlist is intentionally empty until exact `owner/name` slugs for the seven target repos are confirmed. Repo entries may carry a `description` used as scoring context.

## Layout

- `scan.py` — GraphQL discovery, deterministic filters, batched lifecycle refresh, CLI.
- `classifiers/` — `OneShotClassifier` protocol, registry, optional Jev adapter (advisory, dormant).
- `scoring/` — `IssueScorer` protocol, registry, rubric/prompt, validation, pipeline, fake and OpenAI-compatible scorers.
- `score.py` — CLI: `build/discovery.json` → `build/scores.json`, reusing prior scores from state.
- `consolidate.py` — merge scores + discovery into `state.json` and `docs/data.json`.
- `docs/` — static dashboard (`index.html`, `styles.css`, `app.js`) reading `data.json`.
- `design/` — dashboard design references, not deployed.
- `config/repos.yaml` — watchlist, `classification` and `scoring` settings.
- `tests/` — `unittest` suites for filters, retries, refresh, classifier contract, scoring, consolidation.
- `.github/workflows/crumb-radar.yml` — tests on PR/push; state restore, discovery, scoring, consolidation on schedule/dispatch.

## Commands

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export GITHUB_TOKEN=...
python scan.py --mode recent                 # or --mode all
python score.py --provider fake              # scoring without network
python score.py --check                      # preflight config/key/endpoint
python score.py --provider openai_compatible # needs CRUMB_SCORER_API_KEY
python consolidate.py --state state.json     # writes docs/data.json
python -m unittest discover -s tests -v
```

Optional classifier: `pip install -r requirements-classifier.txt` and set `TYPESAFE_API_KEY`.

## Conventions

- Python 3.12, stdlib first; only `PyYAML` is required.
- Keep provider SDKs optional and lazily imported.
- Deterministic filters decide eligibility; classifier and LLM scores are advisory annotations.
- Fail open on provider errors; never drop an issue because a model failed.
- Evidence quotes are resolved to exact source slices; punctuation, markdown/list drift, and ellipsis drift are repaired, paraphrases are rejected.
- Failed scores are retried on later runs from refreshed bodies, bounded by `scoring.max_retry_runs` and `scoring.max_retry_issues_per_run`, and prioritized ahead of never-scored backlog.
- New scoring is capped per run by `scoring.max_new_issues_per_run` (default 20); overflow stays in state for later retries.
- Total score is computed in code (`3.5B + 2.5A + 2W + 2M`), never trusted from the model.
- Do not commit `build/` output, `state.json`, `docs/data.json`, or `docs/state.json`.
- State is pipeline memory; `data.json` is the dashboard view. Both regenerated each run.
- Keep the project small — scope creep is the main risk.

## Open decisions

- Exact repo slugs (including whether llm-d KV Cache / Router are one repo).
- Availability of the `typesafe-sdk` package.
- Which scoring model/provider to standardize on, and the labeled eval set for calibrating the 75 / 6 thresholds.
- Phase 5 dashboard polish after first real data run.
