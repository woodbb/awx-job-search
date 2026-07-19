function addRow() {
  const rows = document.getElementById("pair-rows");
  const template = rows.querySelector(".pair-row").cloneNode(true);
  template.querySelectorAll("input").forEach((el) => (el.value = ""));
  const select = template.querySelector("select[name='key']");
  if (select) select.selectedIndex = 0;
  rows.appendChild(template);
}

function removeRow(btn) {
  const rows = document.getElementById("pair-rows");
  if (rows.children.length > 1) {
    btn.closest(".pair-row").remove();
  }
}

// Autocomplete values for whichever key select changed
document.addEventListener("input", async (e) => {
  if (e.target.matches("select[name='key']")) {
    const row = e.target.closest(".pair-row");
    const valueInput = row.querySelector("input[name='value']");
    await refreshValueList(e.target.value, valueInput.value);
  }
  if (e.target.matches("input[name='value']")) {
    const row = e.target.closest(".pair-row");
    const keySelect = row.querySelector("select[name='key']");
    await refreshValueList(keySelect.value, e.target.value);
  }
});

async function refreshValueList(key, q) {
  if (!key) return;
  try {
    const resp = await fetch(`/api/values?key=${encodeURIComponent(key)}&q=${encodeURIComponent(q || "")}`);
    const values = await resp.json();
    const datalist = document.getElementById("value-list");
    datalist.innerHTML = "";
    values.forEach((v) => {
      const opt = document.createElement("option");
      opt.value = v;
      datalist.appendChild(opt);
    });
  } catch (err) {
    console.error("Failed to load values", err);
  }
}

// --- Sortable results table --------------------------------------------
// Click a column header to sort the search results table by that column,
// toggling ascending/descending on repeated clicks. Sorting happens
// entirely client-side against the rows already rendered on the page.
function initSortableTable() {
  const table = document.getElementById("results-table");
  if (!table) return;

  const tbody = table.querySelector("tbody");
  const headers = table.querySelectorAll("th[data-sort-key]");

  const compareValues = (a, b, type) => {
    if (type === "number") {
      return (parseFloat(a) || 0) - (parseFloat(b) || 0);
    }
    if (type === "date") {
      return (a ? Date.parse(a) : 0) - (b ? Date.parse(b) : 0);
    }
    return a.localeCompare(b, undefined, { sensitivity: "base" });
  };

  headers.forEach((th, columnIndex) => {
    th.addEventListener("click", () => {
      const rows = Array.from(tbody.querySelectorAll("tr")).filter(
        (row) => !row.querySelector(".empty-cell")
      );
      if (!rows.length) return;

      const type = th.dataset.sortType || "string";
      const currentDirection = th.getAttribute("aria-sort");
      const direction = currentDirection === "ascending" ? "descending" : "ascending";

      rows.sort((rowA, rowB) => {
        const cellA = rowA.children[columnIndex];
        const cellB = rowB.children[columnIndex];
        const valueA = cellA ? cellA.dataset.value ?? cellA.textContent.trim() : "";
        const valueB = cellB ? cellB.dataset.value ?? cellB.textContent.trim() : "";
        const result = compareValues(valueA, valueB, type);
        return direction === "ascending" ? result : -result;
      });

      rows.forEach((row) => tbody.appendChild(row));

      headers.forEach((header) => {
        header.removeAttribute("aria-sort");
        header.classList.remove("sorted-asc", "sorted-desc");
      });
      th.setAttribute("aria-sort", direction);
      th.classList.add(direction === "ascending" ? "sorted-asc" : "sorted-desc");
    });
  });
}

document.addEventListener("DOMContentLoaded", initSortableTable);

// --- Async search (spinner + no request-timeout) ------------------------
//
// The search form no longer submits as a normal page navigation. Instead it
// POSTs to /api/search/start, which kicks the (potentially long, many-day)
// AWX scan off on a background thread and returns immediately with a job
// id; we then poll /api/search/status/<job_id> until it's done. This is
// what keeps a big lookback window from ever timing out an open HTTP
// request, and lets us show a spinner + grey out the page while it runs.
const POLL_INTERVAL_MS = 1000;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function jobDetailUrl(id) {
  const tpl = document.querySelector('meta[name="job-url-template"]')?.content || "/job/999999";
  return tpl.replace("999999", String(id));
}

function setSearching(isSearching, message) {
  const shell = document.getElementById("app-shell");
  const overlay = document.getElementById("search-overlay");
  const overlayText = document.getElementById("search-overlay-text");
  const submitBtn = document.querySelector(".search-submit");

  if (shell) shell.classList.toggle("is-searching", isSearching);
  if (overlay) overlay.hidden = !isSearching;
  if (overlayText && message) overlayText.textContent = message;
  if (submitBtn) submitBtn.disabled = isSearching;
}

function showJsError(message) {
  const stack = document.getElementById("js-alert-stack");
  if (!stack) return;
  stack.innerHTML = "";
  const alert = document.createElement("div");
  alert.className = "alert alert-error";
  alert.textContent = message;
  stack.appendChild(alert);
}

function clearJsError() {
  const stack = document.getElementById("js-alert-stack");
  if (stack) stack.innerHTML = "";
}

function buildSearchParams(form) {
  const formData = new FormData(form);
  const keys = formData.getAll("key");
  const values = formData.getAll("value");
  const params = new URLSearchParams();
  keys.forEach((k, i) => {
    if (k) {
      params.append("key", k);
      params.append("value", values[i] || "");
    }
  });
  params.set("match", formData.get("match") || "contains");
  const status = formData.get("status");
  if (status) params.set("status", status);
  const days = formData.get("days");
  if (days) params.set("days", days);
  return params;
}

function formatCreated(iso) {
  if (!iso) return "";
  // Server sends naive AWX timestamps (already the time to display as-is);
  // avoid any implicit timezone conversion by trimming the ISO string
  // rather than parsing/reformatting it through Date.
  return iso.replace("T", " ").slice(0, 16);
}

function ensureResultsSection() {
  let section = document.getElementById("results-section");
  if (section) return section;

  section = document.createElement("section");
  section.className = "card results-card";
  section.id = "results-section";
  section.innerHTML = `
    <div class="results-header">
      <h2>Results</h2>
      <span class="results-count" id="results-count"></span>
    </div>
    <div class="table-scroll">
      <table id="results-table">
        <thead>
          <tr>
            <th data-sort-key="id" data-sort-type="number">ID</th>
            <th data-sort-key="name" data-sort-type="string">Name</th>
            <th data-sort-key="kind" data-sort-type="string">Type</th>
            <th data-sort-key="template" data-sort-type="string">Template</th>
            <th data-sort-key="status" data-sort-type="string">Status</th>
            <th data-sort-key="created" data-sort-type="date">Created</th>
            <th data-sort-key="extra_vars" data-sort-type="number">Extra Vars (matched)</th>
          </tr>
        </thead>
        <tbody id="results-tbody"></tbody>
      </table>
    </div>`;

  const searchCard = document.querySelector(".search-card");
  searchCard.insertAdjacentElement("afterend", section);
  initSortableTable();
  return section;
}

function renderResults(jobs, scanned) {
  const section = ensureResultsSection();
  const countEl = section.querySelector("#results-count");
  const tbody = section.querySelector("#results-tbody");

  countEl.textContent =
    `${jobs.length} match${jobs.length !== 1 ? "es" : ""}` + (scanned ? ` \u2014 ${scanned} jobs scanned` : "");

  tbody.innerHTML = "";
  if (!jobs.length) {
    const row = document.createElement("tr");
    row.innerHTML = `<td colspan="7" class="empty-cell">No jobs matched your search.</td>`;
    tbody.appendChild(row);
    return;
  }

  jobs.forEach((job) => {
    const row = document.createElement("tr");

    const idCell = document.createElement("td");
    idCell.dataset.value = job.id;
    const link = document.createElement("a");
    link.className = "row-link";
    link.href = jobDetailUrl(job.id);
    link.textContent = job.id;
    idCell.appendChild(link);

    const nameCell = document.createElement("td");
    nameCell.dataset.value = job.name || "";
    nameCell.textContent = job.name || "";

    const kindCell = document.createElement("td");
    kindCell.dataset.value = job.kind;
    kindCell.textContent = job.kind === "workflow_job" ? "Workflow" : "Job";

    const templateCell = document.createElement("td");
    templateCell.dataset.value = job.job_template_name || "";
    templateCell.textContent = job.job_template_name || "";

    const statusCell = document.createElement("td");
    statusCell.dataset.value = job.status || "";
    const badge = document.createElement("span");
    badge.className = `badge badge-${job.status}`;
    badge.textContent = job.status;
    statusCell.appendChild(badge);

    const createdCell = document.createElement("td");
    createdCell.dataset.value = job.created || "";
    createdCell.textContent = formatCreated(job.created);

    const varsCell = document.createElement("td");
    const entries = Object.entries(job.extra_vars || {});
    varsCell.dataset.value = entries.length;
    const tagList = document.createElement("div");
    tagList.className = "tag-list";
    entries.forEach(([k, v]) => {
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = `${k}=${v}`;
      tagList.appendChild(tag);
    });
    varsCell.appendChild(tagList);

    row.append(idCell, nameCell, kindCell, templateCell, statusCell, createdCell, varsCell);
    tbody.appendChild(row);
  });
}

async function refreshKeysAndValues(days) {
  try {
    const resp = await fetch(`/api/keys${days ? `?days=${encodeURIComponent(days)}` : ""}`);
    if (!resp.ok) return;
    const keys = await resp.json();
    if (!Array.isArray(keys)) return;
    document.querySelectorAll("select[name='key']").forEach((select) => {
      const current = select.value;
      select.innerHTML = '<option value="">-- select extra_var key --</option>';
      keys.forEach((key) => {
        const opt = document.createElement("option");
        opt.value = key;
        opt.textContent = key;
        if (key === current) opt.selected = true;
        select.appendChild(opt);
      });
    });
  } catch (err) {
    console.error("Failed to refresh keys", err);
  }
}

async function pollSearchStatus(jobId) {
  while (true) {
    const resp = await fetch(`/api/search/status/${encodeURIComponent(jobId)}`);
    if (resp.status === 401) {
      window.location.href = "/login";
      return;
    }
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(data.error || "Lost track of the running search.");
    }
    const data = await resp.json();
    if (data.status === "running") {
      const scanned = data.scanned || 0;
      setSearching(true, scanned ? `Searching AWX jobs\u2026 ${scanned} scanned so far` : "Searching AWX jobs\u2026");
      await sleep(POLL_INTERVAL_MS);
      continue;
    }
    if (data.status === "error") {
      throw new Error(data.error || "Search failed.");
    }
    return data;
  }
}

async function runSearch(form) {
  const params = buildSearchParams(form);
  clearJsError();
  setSearching(true, "Starting search\u2026");
  try {
    const startResp = await fetch(`/api/search/start?${params.toString()}`);
    if (startResp.status === 401) {
      window.location.href = "/login";
      return;
    }
    if (!startResp.ok) {
      const data = await startResp.json().catch(() => ({}));
      throw new Error(data.error || `Could not start the search (HTTP ${startResp.status}).`);
    }
    const { job_id: jobId } = await startResp.json();
    const result = await pollSearchStatus(jobId);
    renderResults(result.jobs || [], result.scanned || 0);
    history.replaceState(null, "", `/search?${params.toString()}`);
    refreshKeysAndValues(params.get("days"));
  } catch (err) {
    console.error("Search failed", err);
    showJsError(err.message || "Search failed.");
  } finally {
    setSearching(false);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("search-form");
  if (!form) return;
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    runSearch(form);
  });
});

