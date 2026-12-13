# CrumbRadar — agent context

Daily radar for overlooked, high-impact AI-infrastructure issues worth contributing to. See `docs/ROADMAP.md` for phases and scope.

## Current state

- `main`: Phase 1 only (bootstrap workflow).
- `feature/phase-2-discovery` (PR #2): scanner, filters, optional classifier, tests. Local fix commit `e84587a` may be unpushed.
- `config/repos.yaml` watchlist is intentionally empty until exact `owner/name` slugs for the seven target repos are confirmed.

## Layout

- `scan.py` — GraphQL discovery, deterministic filters, batched lifecycle refresh, CLI.
- `classifiers/` — `OneShotClassifier` protocol, registry, optional Jev adapter.
- `config/repos.yaml` — watchlist and `classification` settings.
- `tests/` — `unittest` suites for filters, retries, refresh, classifier contract.
- `.github/workflows/crumb-radar.yml` — tests on PR/push, discovery on schedule/dispatch.

## Commands

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export GITHUB_TOKEN=...
python scan.py --mode recent      # or --mode all
python -m unittest discover -s tests -v
```

Optional classifier: `pip install -r requirements-classifier.txt` and set `TYPESAFE_API_KEY`.

## Conventions

- Python 3.12, stdlib first; only `PyYAML` is required.
- Keep provider SDKs optional and lazily imported.
- Deterministic filters decide eligibility; classifier and LLM scores are advisory annotations.
- Fail open on provider errors; never drop an issue because a model failed.
- Do not commit `build/` output or generated `docs/data.json`.
- Keep the project small — scope creep is the main risk.

## Open decisions

- Exact repo slugs (including whether llm-d KV Cache / Router are one repo).
- Availability of the `typesafe-sdk` package.
- Phase 3 contract: model, prompt, score schema, thresholds, caching.
