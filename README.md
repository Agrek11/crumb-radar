# CrumbRadar

CrumbRadar is a lightweight Python-based AI OSS intelligence tool for discovering overlooked, high-impact engineering issues across AI infrastructure, systems, and application repositories.

## Phase 2: discovery

The scanner reads the repository watchlist from `config/repos.yaml`, discovers open issues through GitHub GraphQL, and applies deterministic hard exclusions while preserving weak signals.

### Repository configuration

Select repositories manually in `config/repos.yaml`:

```yaml
repositories:
  - owner/repository
```

The list is intentionally empty until the final watchlist is selected. An empty list is a safe no-op.

### Run locally

Requires Python 3.12 and a GitHub token with access to the selected repositories.

```bash
python -m pip install -r requirements.txt
export GITHUB_TOKEN=...
python scan.py --mode recent
python scan.py --mode all
```

- `recent`: open issues created or updated in the last 30 days.
- `all`: all open issues, regardless of age.
- Output: `build/discovery.json` (generated and not committed).

Transient GitHub failures (`429`/`5xx` responses and `RATE_LIMITED`/`SECONDARY_RATE_LIMIT` errors) are retried up to 4 attempts with exponential backoff, honouring `Retry-After` and `X-RateLimit-Reset` when GitHub sends them.

### Deterministic rubric

Hard exclusions:
- Assigned issues.
- Locked issues.
- Issues with an open linked pull request.
- Issues resolved by a merged linked pull request.

Soft signals retained on eligible issues:
- Inactive for more than 90 days.
- More than 15 comments.
- Body shorter than 150 characters.
- `help wanted` and `good first issue` labels.

Closed issues are not part of new discovery. Closed, unmerged linked PRs do not automatically exclude an issue.

Content-based spam detection is intentionally not automated; no keyword heuristics are used to discard issues.

### Optional one-shot classifier

A provider-neutral adapter runs after deterministic hard filters. Jev is the first provider; additional one-shot classifiers can be added by implementing the `OneShotClassifier` contract and registering a factory in `classifiers/__init__.py`.

Classification is disabled by default. To enable Jev, configure:

```yaml
classification:
  enabled: true
  provider: typesafe_jev
  options:
    model: jev-latest
```

Set `TYPESAFE_API_KEY` in the environment (or as a GitHub Actions secret). Results are advisory annotations (`relevant`, `noise`, or `uncertain`); they do not change deterministic eligibility. Provider errors are recorded and fail open, retaining the issue.

The provider SDK is optional and is not installed with `requirements.txt`, so discovery runs without it. Install the pinned SDK only when enabling Jev:

```bash
python -m pip install -r requirements-classifier.txt
```

The adapter is imported lazily, so a missing SDK produces a clear error instead of breaking discovery.

### Existing issue refresh

The scanner exposes an optional `--existing-issues` input for lifecycle refresh. Phase 4 will connect this to persisted dashboard state. Until then, a normal Phase 2 run has no prior dashboard dataset to refresh. Known issues are refreshed with batched GraphQL alias queries, duplicates are collapsed, and issues already discovered in the same run are not refreshed twice.

### Tests

```bash
python -m unittest discover -s tests -v
```

CI runs the unit tests on every push to `main` and on pull requests that touch the scanner, classifiers, config, tests, or dependency files. Scheduled and manually dispatched runs additionally execute discovery and upload the JSON artifact. The optional classifier SDK is installed only when `TYPESAFE_API_KEY` is configured.
