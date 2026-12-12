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

Content-based spam detection is intentionally not automated yet; no keyword heuristics are used to discard issues. Jev classification is deferred as a future enhancement.

### Existing issue refresh

The scanner exposes an optional `--existing-issues` input for lifecycle refresh. Phase 4 will connect this to persisted dashboard state. Until then, a normal Phase 2 run has no prior dashboard dataset to refresh.

### Tests

```bash
python -m unittest discover -s tests -v
```
