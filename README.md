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

The scanner exposes an optional `--existing-issues` input for lifecycle refresh. In the pipeline, `consolidate.py` persists state across runs so the next scan refreshes known issues with batched GraphQL alias queries; duplicates are collapsed, and issues already discovered in the same run are not refreshed twice.

### Phase 3: scoring

Candidates are scored on four weighted dimensions: Backend & Systems Fit 35%, Actionability & Repro Clarity 25%, War Dogs Signal 20%, Mergeability & Scope 20%. An issue is surfaced only when `total >= 75` **and** backend fit `>= 6`.

```bash
python score.py --provider fake                        # deterministic, no network
python score.py --provider openai_compatible \
  --model gpt-4.1-mini                                 # reads build/discovery.json
```

Scoring is disabled by default through `scoring.enabled` in `config/repos.yaml`. The optional per-repo `description` entries are passed to the model as context.

The OpenAI-compatible adapter uses only the standard library and works with any compatible endpoint (`base_url`), including OpenAI, OpenRouter, Groq, Together, Ollama, vLLM, and the Anthropic/Gemini compatibility endpoints. The key is read from `CRUMB_SCORER_API_KEY`. An ad-hoc provider only needs to implement `IssueScorer.score()` and register a factory in `scoring/__init__.py`.

Output goes to `build/scores.json` (never committed):

- Scores, rationales and verbatim evidence per dimension, plus the computed total.
- Effort tier (`warm-up`, `systems`, `skip`), `why_crumb`, `needs_gpu` (independent flag), `gpu_notes` and `red_flags`.
- `model`, `provider` and `rubric_version` for reproducibility.
- Deterministic eligibility is never changed, and near-misses are retained with `surfaced: false`.

Provider output is validated strictly (0–10 integers, enums, evidence must appear in the issue text). A malformed response gets one retry, then the issue is recorded with `status: "error"` rather than dropped. Unchanged issues are reused from the existing scores file via a content fingerprint.

### Phase 4: consolidation

`consolidate.py` merges discovery, scores and the previous state into one durable `state.json` plus the dashboard's `docs/data.json`.

```bash
python consolidate.py \
  --discovery build/discovery.json \
  --scores build/scores.json \
  --state state.json \
  --data docs/data.json
```

- New issues are added with `first_seen`; existing ones update metadata and lifecycle status while preserving `first_seen`.
- Lifecycle status: `open`, `closed`, `assigned`, `locked`, `linked_pr`, `merged_pr`, `missing`.
- Closed or otherwise terminal issues are removed 7 days after they close; open issues never expire.
- State is capped at 2,000 issues (oldest terminal entries evicted first).
- Scoring errors never overwrite a previous good score.
- Dashboard data is ranked by total score and includes rationales, evidence, effort, GPU flag and lifecycle reasons. Pagination, sorting and filtering happen client-side.

Persistence in CI: the state file is restored from the Actions cache (`state-` prefix), falls back to the deployed `state.json`, then starts empty on bootstrap. Updated state is saved back under `state-${{ github.run_id }}`. Nothing generated is committed.

### Phase 5: dashboard

The dashboard is static vanilla HTML, CSS and JavaScript in `docs/`:

- `docs/index.html` — shell and table layout (based on `design/dashboard-palette-v3.html`).
- `docs/styles.css` — dark signal palette, score tiers, expandable detail styling.
- `docs/app.js` — reads `docs/data.json`, ranks, filters, sorts and paginates client-side (10 rows per page).

Behavior:

- Ranked list with issue, repo, score, War Dogs, status, GPU flag and last-seen time.
- Score color tiers: 90+ mint, 80–89 blue, 75–79 amber, below 75 muted.
- Issue titles and repo names link to GitHub (no underline); clicking elsewhere in a row expands the evidence panel.
- The expandable panel shows the `why_crumb` summary, all four dimension scores with rationales and quoted evidence, effort with its definition, GPU notes, dates, red flags and a direct issue link.
- Search, repo/status/effort/GPU filters and column sorting run entirely in the browser. The result count appears next to the section title.

Deployment: the workflow copies `state.json` to `docs/state.json`, uploads `docs/` as the Pages artifact and deploys it with `actions/deploy-pages`. Generated files (`state.json`, `docs/data.json`, `docs/state.json`) stay gitignored. Pages is enabled with **Settings → Pages → Source: GitHub Actions**, and each scan deploys the latest build to `https://agrek11.github.io/crumb-radar/`.

### Phase 6: scoring resilience

Scoring is the only step that can block the pipeline, so it now fails loudly and recovers quietly:

- **Preflight** (`python score.py --check`): when the watchlist is non-empty, the workflow validates the provider config, key presence and `GET /models` reachability before discovery. A missing key, rejected credentials or unreachable endpoint aborts the run with a clear message instead of deploying an empty dashboard. A `404/405` from `/models` is accepted because not every gateway exposes it.
- **Pending retries**: open issues whose earlier scoring failed are retried on later runs using the fresh issue bodies already fetched during lifecycle refresh. Defaults: 10 retries per run, 3 runs total (`scoring.max_retry_issues_per_run`, `scoring.max_retry_runs`). Exhausted issues stay in state but never surface.
- **Honest dashboard**: the overview shows an **Awaiting score** count, so failed scoring is visible rather than silent.
- Failed scoring still never drops an issue and never overwrites a previous good score.

The `--check` flag is harmless when the watchlist is empty:

```bash
python score.py --check
```

#### Free / low-cost scoring

The adapter is OpenAI-compatible, so a free OpenRouter model works by changing only configuration:

```yaml
scoring:
  enabled: true
  provider: openai_compatible
  options:
    model: google/gemma-4-31b-it:free
    base_url: https://openrouter.ai/api/v1
```

Free models are rate-limited and less consistent than paid models; strict validation plus the retry queue handles occasional bad responses, but for a daily production run a cheap paid model (`gpt-4.1-mini`) is more predictable. Gemini's OpenAI-compatible endpoint is another low-cost option.

### Tests

```bash
python -m unittest discover -s tests -v
```

CI runs the unit tests on every push to `main` and on pull requests that touch the scanner, classifiers, config, docs, tests, or dependency files. Scheduled and manually dispatched runs preflight the scoring provider, execute discovery, consolidate state and deploy the dashboard to GitHub Pages. The optional classifier SDK is installed only when `TYPESAFE_API_KEY` is configured.
