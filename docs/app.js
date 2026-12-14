const state = {
  issues: [],
  ranks: new Map(),
  page: 1,
  size: 10,
  sort: "score",
  dir: -1,
  expanded: null,
};

const SORT_LABELS = {
  rank: "rank",
  title: "title",
  repo: "repo",
  score: "score",
  war: "War Dogs",
  status: "status",
  gpu: "GPU",
  last: "last seen",
};

const STATUS_LABELS = {
  open: "open",
  assigned: "assigned",
  locked: "locked",
  linked_pr: "linked pr",
  merged_pr: "merged pr",
  closed: "closed",
  missing: "missing",
};

const STATUS_ORDER = [
  "open", "assigned", "locked", "linked_pr", "merged_pr", "closed", "missing",
];

const EFFORT_NOTES = {
  "warm-up": "Localized fix, clear reproduction, laptop-testable. Usually 2–6 hours.",
  systems: "Concurrency, lifecycle or networking work needing investigation and tests. Usually 1–3 days.",
  skip: "Excessive scope, unclear ownership, or impractical infrastructure.",
};

const DIMENSIONS = [
  ["backend_fit", "Backend fit"],
  ["actionability", "Actionability"],
  ["war_dogs", "War Dogs"],
  ["mergeability", "Mergeability"],
];

const $ = (id) => document.getElementById(id);

function escapeHtml(value) {
  const text = value === undefined || value === null ? "" : value;
  return String(text).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[char]));
}

function dimensionScore(issue, key) {
  const scores = issue.scores || {};
  const dimension = scores[key] || {};
  return asNumber(dimension.score);
}

function asNumber(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : -1;
}

function repoShort(repo) {
  const parts = String(repo || "").split("/");
  return parts.length > 1 ? parts[1] : String(repo || "");
}

function repoHref(repo) {
  return `https://github.com/${encodeURIComponent(String(repo || "")).replace(/%2F/g, "/")}`;
}

function issueHref(issue) {
  const url = String(issue.url || "");
  if (/^https:\/\/github\.com\//.test(url)) return url;
  return `https://github.com/${issue.repo}/issues/${issue.number}`;
}

function relTime(iso) {
  const time = Date.parse(iso || "");
  if (Number.isNaN(time)) return "—";
  const seconds = Math.max(0, (Date.now() - time) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  if (seconds < 30 * 86400) return `${Math.floor(seconds / 86400)}d ago`;
  return shortDate(iso);
}

function shortDate(iso) {
  const time = Date.parse(iso || "");
  if (Number.isNaN(time)) return "—";
  return new Date(time).toLocaleDateString(undefined, {
    month: "short", day: "2-digit", year: "numeric",
  });
}

function shortDateTime(iso) {
  const time = Date.parse(iso || "");
  if (Number.isNaN(time)) return "—";
  return new Date(time).toLocaleString(undefined, {
    month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

function scoreTier(total) {
  if (typeof total !== "number") return "s0";
  if (total >= 90) return "s90";
  if (total >= 80) return "s80";
  if (total >= 75) return "s75";
  return "s0";
}

function computeRanks(issues) {
  state.ranks.clear();
  const ordered = [...issues].sort((a, b) =>
    asNumber(b.total) - asNumber(a.total)
    || String(a.issue_id).localeCompare(String(b.issue_id))
  );
  ordered.forEach((issue, index) => state.ranks.set(issue.issue_id, index + 1));
}

function filteredIssues() {
  const query = $("q").value.trim().toLowerCase();
  const repo = $("repo").value;
  const status = $("status").value;
  const effort = $("effort").value;
  const gpu = $("gpu").value;

  const rows = state.issues.filter((issue) => {
    if (query) {
      const haystack = `${issue.title} ${issue.repo} ${issue.issue_id}`.toLowerCase();
      if (!haystack.includes(query)) return false;
    }
    if (repo && issue.repo !== repo) return false;
    if (status && issue.status !== status) return false;
    if (effort && issue.effort !== effort) return false;
    if (gpu === "yes" && !issue.needs_gpu) return false;
    if (gpu === "no" && issue.needs_gpu) return false;
    return true;
  });

  rows.sort((a, b) => {
    let av;
    let bv;
    switch (state.sort) {
      case "rank":
        av = state.ranks.get(a.issue_id) || 0;
        bv = state.ranks.get(b.issue_id) || 0;
        break;
      case "title":
        av = String(a.title || "");
        bv = String(b.title || "");
        break;
      case "repo":
        av = String(a.repo || "");
        bv = String(b.repo || "");
        break;
      case "war":
        av = dimensionScore(a, "war_dogs");
        bv = dimensionScore(b, "war_dogs");
        break;
      case "status":
        av = String(a.status || "");
        bv = String(b.status || "");
        break;
      case "gpu":
        av = a.needs_gpu ? 1 : 0;
        bv = b.needs_gpu ? 1 : 0;
        break;
      case "last":
        av = Date.parse(a.last_seen || "") || 0;
        bv = Date.parse(b.last_seen || "") || 0;
        break;
      case "score":
      default:
        av = asNumber(a.total);
        bv = asNumber(b.total);
        break;
    }
    if (typeof av === "string") return av.localeCompare(bv) * state.dir;
    return (av - bv) * state.dir;
  });

  return rows;
}

function rowHtml(issue) {
  const expanded = state.expanded === issue.issue_id;
  const rank = String(state.ranks.get(issue.issue_id) || "—").padStart(2, "0");
  const total = typeof issue.total === "number" ? Math.round(issue.total) : null;
  const war = typeof issue.scores === "object" && issue.scores && issue.scores.war_dogs
    ? issue.scores.war_dogs.score
    : undefined;
  const status = issue.status || "open";
  const scoreCell = total === null
    ? '<span class="score s0">—</span>'
    : `<span class="score ${scoreTier(total)}">${total}</span>`;
  const warCell = Number.isFinite(war)
    ? `<div class="signal"><div class="bar"><i style="width:${Math.max(0, Math.min(10, war)) * 10}%"></i></div><b>${war}</b></div>`
    : '<span class="muted">—</span>';

  return `
    <tr class="main ${expanded ? "active" : ""}" data-id="${escapeHtml(issue.issue_id)}" tabindex="0" aria-expanded="${expanded}">
      <td class="rank">${rank}</td>
      <td class="issue">
        <a class="issue-link" href="${issueHref(issue)}" target="_blank" rel="noopener">
          <strong>${escapeHtml(issue.title)}</strong>
        </a>
        <small>${escapeHtml(issue.issue_id)}</small>
      </td>
      <td class="repo">
        <a class="repo-link" href="${repoHref(issue.repo)}" target="_blank" rel="noopener" title="${escapeHtml(issue.repo)}">${escapeHtml(repoShort(issue.repo))}</a>
      </td>
      <td>${scoreCell}</td>
      <td>${warCell}</td>
      <td><span class="tag ${escapeHtml(status)}">${escapeHtml(STATUS_LABELS[status] || status)}</span></td>
      <td>${issue.needs_gpu ? '<span class="tag gpu">GPU</span>' : '<span class="muted">—</span>'}</td>
      <td class="seen">${relTime(issue.last_seen)}</td>
      <td class="chev">${expanded ? "−" : "+"}</td>
    </tr>
    ${expanded ? detailRow(issue) : ""}`;
}

function detailRow(issue) {
  const dimensions = DIMENSIONS.map(([key, label]) => {
    const scores = issue.scores || {};
    const dimension = scores[key];
    if (!dimension) return "";
    const evidence = (dimension.evidence || [])
      .slice(0, 2)
      .map((quote) => `<blockquote>${escapeHtml(quote)}</blockquote>`)
      .join("");
    return `
      <div class="dim">
        <div class="dim-head"><span>${label}</span><b>${escapeHtml(dimension.score)}</b></div>
        <p>${escapeHtml(dimension.rationale || "")}</p>
        ${evidence}
      </div>`;
  }).join("");

  const flags = (issue.red_flags || [])
    .map((flag) => `<span class="flag">${escapeHtml(flag)}</span>`)
    .join("");

  const effort = issue.effort
    ? `<b>${escapeHtml(issue.effort)}</b><em>${escapeHtml(EFFORT_NOTES[issue.effort] || "")}</em>`
    : "<b>—</b>";
  const gpu = issue.needs_gpu
    ? `<b>Required</b><em>${escapeHtml(issue.gpu_notes || "No hardware notes provided.")}</em>`
    : "<b>Not required</b>";

  return `
    <tr class="details show">
      <td colspan="9">
        <div class="detail-inner">
          ${issue.why_crumb ? `<p class="why">${escapeHtml(issue.why_crumb)}</p>` : ""}
          ${dimensions ? `<div class="breakdown">${dimensions}</div>` : ""}
          <div class="detail-foot">
            <div class="fact"><span>Effort</span>${effort}</div>
            <div class="fact"><span>First seen</span><b>${shortDate(issue.first_seen)}</b></div>
            <div class="fact"><span>Last seen</span><b>${relTime(issue.last_seen)}</b></div>
            <div class="fact"><span>Closed</span><b>${shortDate(issue.closed_at)}</b></div>
            <div class="fact"><span>GPU</span>${gpu}</div>
            <a class="detail-link" href="${issueHref(issue)}" target="_blank" rel="noopener">Open issue ↗</a>
          </div>
          ${flags ? `<div class="flags">${flags}</div>` : ""}
        </div>
      </td>
    </tr>`;
}

function renderOverview(data) {
  const issues = state.issues;
  const repos = new Set(issues.map((issue) => issue.repo).filter(Boolean));
  const weekAgo = Date.now() - 7 * 86400 * 1000;
  const fresh = issues.filter((issue) => (Date.parse(issue.first_seen || "") || 0) >= weekAgo).length;

  $("qualified").textContent = String(issues.length).padStart(2, "0");
  $("repos").textContent = String(repos.size).padStart(2, "0");
  $("fresh").textContent = String(fresh).padStart(2, "0");
  $("pending").textContent = String(data.pending || 0).padStart(2, "0");
  $("pending").classList.toggle("warn", Number(data.pending) > 0);
  $("lastScan").textContent = shortDateTime(data.generated_at);
}

function render() {
  const rows = filteredIssues();
  const pages = Math.max(1, Math.ceil(rows.length / state.size));
  state.page = Math.min(state.page, pages);
  const start = (state.page - 1) * state.size;
  const visible = rows.slice(start, start + state.size);

  $("count").textContent = `(${rows.length})`;
  $("page").textContent = `${state.page} / ${pages}`;
  $("prev").disabled = state.page === 1;
  $("next").disabled = state.page >= pages;
  $("sortNote").textContent = `Sorted by ${SORT_LABELS[state.sort] || "score"} ${state.dir === -1 ? "↓" : "↑"}`;

  if (!visible.length) {
    $("rows").innerHTML = state.issues.length
      ? '<tr><td colspan="9" class="empty">No matching issues. Try clearing a filter.</td></tr>'
      : '<tr><td colspan="9" class="empty">No crumbs yet. The next scan will fill this in.</td></tr>';
    return;
  }
  $("rows").innerHTML = visible.map(rowHtml).join("");
}

function populateFilters() {
  const repoSelect = $("repo");
  const currentRepo = repoSelect.value;
  const repos = [...new Set(state.issues.map((issue) => issue.repo).filter(Boolean))]
    .sort((a, b) => repoShort(a).localeCompare(repoShort(b)));
  repoSelect.innerHTML = '<option value="">All repos</option>' + repos
    .map((repo) => `<option value="${escapeHtml(repo)}">${escapeHtml(repoShort(repo))}</option>`)
    .join("");
  repoSelect.value = repos.includes(currentRepo) ? currentRepo : "";

  const statusSelect = $("status");
  const currentStatus = statusSelect.value;
  const statuses = STATUS_ORDER.filter(
    (status) => state.issues.some((issue) => (issue.status || "open") === status)
  );
  statusSelect.innerHTML = '<option value="">Any status</option>' + statuses
    .map((status) => `<option value="${status}">${STATUS_LABELS[status]}</option>`)
    .join("");
  statusSelect.value = statuses.includes(currentStatus) ? currentStatus : "";
}

function setSignalStatus(generatedAt) {
  const generated = Date.parse(generatedAt || "");
  const stale = Number.isNaN(generated) || Date.now() - generated > 36 * 3600 * 1000;
  $("signal").classList.toggle("stale", stale);
  $("statusText").textContent = stale ? "STALE SIGNAL" : "FRESH SIGNAL";
}

async function load() {
  try {
    const response = await fetch(`data.json?t=${Date.now()}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    state.issues = Array.isArray(data.issues) ? data.issues : [];
    computeRanks(state.issues);
    populateFilters();
    renderOverview(data);
    setSignalStatus(data.generated_at);
    render();
  } catch (error) {
    $("signal").classList.add("stale");
    $("statusText").textContent = "SIGNAL UNAVAILABLE";
    $("rows").innerHTML = `<tr><td colspan="9" class="empty">Could not load <code>data.json</code> (${escapeHtml(error.message)}). The next scan will refresh it.</td></tr>`;
  }
}

function toggle(issueId) {
  state.expanded = state.expanded === issueId ? null : issueId;
  render();
}

$("rows").addEventListener("click", (event) => {
  if (event.target.closest("a")) return;
  const row = event.target.closest("tr.main");
  if (row) toggle(row.dataset.id);
});

$("rows").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" && event.key !== " ") return;
  const row = event.target.closest("tr.main");
  if (!row) return;
  event.preventDefault();
  toggle(row.dataset.id);
});

["q", "repo", "status", "effort", "gpu"].forEach((id) => {
  $(id).addEventListener(id === "q" ? "input" : "change", () => {
    state.page = 1;
    state.expanded = null;
    render();
  });
});

$("prev").addEventListener("click", () => {
  state.page -= 1;
  state.expanded = null;
  render();
});

$("next").addEventListener("click", () => {
  state.page += 1;
  state.expanded = null;
  render();
});

document.querySelectorAll("th[data-k]").forEach((header) => {
  const activate = () => {
    const key = header.dataset.k;
    if (state.sort === key) {
      state.dir *= -1;
    } else {
      state.sort = key;
      state.dir = key === "title" || key === "repo" || key === "status" ? 1 : -1;
    }
    state.page = 1;
    state.expanded = null;
    render();
  };
  header.addEventListener("click", activate);
  header.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      activate();
    }
  });
});

load();
