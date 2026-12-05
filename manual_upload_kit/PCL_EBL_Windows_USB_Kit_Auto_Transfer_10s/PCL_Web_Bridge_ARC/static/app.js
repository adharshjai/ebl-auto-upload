"use strict";
const $ = (id) => document.getElementById(id);
const all = (selector) => [...document.querySelectorAll(selector)];
const parameters = new URLSearchParams(location.hash.slice(1));
if (parameters.has("key")) {
  sessionStorage.setItem("pcl-session", parameters.get("key"));
  history.replaceState(null, "", location.pathname);
}
const sessionKey = sessionStorage.getItem("pcl-session") || "";
let state, route = "globus", engine = "sql", selected, preview, receiptId = null;
let searchOffset = 0, resultRows = [], detailDocument = null, lastSearch = "";
let toastTimer, browsePath = "/pcl_photonics", activitySignature = "", agentBusy = false;
let watcherRequest = null, choosingWatchFolder = false, recentFolderSignature = "";
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function notify(message, type = "success", persistent = false) {
  clearTimeout(toastTimer);
  $("notification").textContent = message;
  $("notification").className = `toast ${type}`;
  if (!persistent) toastTimer = setTimeout(() => $("notification").classList.add("hidden"), type === "error" ? 14000 : 9000);
}
async function api(path, options = {}) {
  const response = await fetch(path, {...options, headers: {"X-PCL-Key": sessionKey, ...(options.headers || {})}});
  const value = await response.json();
  if (!response.ok) {
    const error = new Error(value.error || "The local service could not complete this request.");
    error.status = response.status;
    throw error;
  }
  return value;
}
async function action(name, args = {}, button) {
  if (button) button.disabled = true;
  const pickerMessage = name === "choose_watch_folder" ? "Choose the parent folder to watch on this computer." : "Choose the data in the native file picker on this computer.";
  notify(["choose_source", "import_metadata", "choose_watch_folder"].includes(name) ? pickerMessage : "Working locally. Complete any browser sign-in / terminal prompts that open.", "working", true);
  try {
    const receipt = await api("/api/action", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({action: name, args})});
    while (true) {
      const job = await api(`/api/job?id=${encodeURIComponent(receipt.job_id)}`);
      if (job.state === "FAILED") throw new Error(job.error);
      if (job.state === "SUCCEEDED") {
        await refresh();
        notify(job.result?.message || (job.result?.cancelled ? "Selection cancelled. Nothing was uploaded." : "Action completed."));
        return job.result;
      }
      await sleep(800);
    }
  } catch (error) {
    notify(error.message, "error");
    try { await refresh(); } catch (_) { /* keep the useful original error */ }
    throw error;
  } finally {
    if (button) button.disabled = false;
  }
}
function bind(id, handler) {
  $(id).addEventListener("click", (event) => Promise.resolve().then(() => handler(event)).catch(() => {}));
}
function showPage(page) {
  if (!["upload", "find", "activity", "settings"].includes(page)) page = "upload";
  all(".page").forEach((element) => element.classList.toggle("hidden", element.id !== `page-${page}`));
  all("[data-page]").forEach((element) => { element.classList.toggle("active", element.dataset.page === page); element.setAttribute("aria-current", element.dataset.page === page ? "page" : "false"); });
  $("breadcrumb").textContent = "Workspace / " + ({upload: "Upload data", find: "Find data", activity: "Activity", settings: "Settings"})[page];
  if (page === "settings") refreshWatcher(true);
  else watcherRequest?.abort();
  if (page === "activity" && state) refresh().catch((error) => notify(error.message, "error"));
  window.scrollTo({top: 0});
}
all("[data-page]").forEach((button) => button.addEventListener("click", () => showPage(button.dataset.page)));
all("[data-close]").forEach((button) => button.addEventListener("click", () => $(button.dataset.close).close()));
document.querySelector(".brand").addEventListener("click", (event) => { event.preventDefault(); showPage("upload"); });

function renderWatcher(watcher) {
  setAutoFolderBusy(watcher.transfer_active ?? Boolean(watcher.recent?.some(
    (job) => job.stage === "SUBMITTING" || job.stage === "ACTIVE")));
  const labels = {running: "Watching", starting: "Starting", switching: "Switching folder", stopped: "Stopped", error: "Error"};
  const badge = $("watch-state");
  const label = labels[watcher.state] || "Status unavailable";
  if (badge.textContent !== label) badge.textContent = label;
  badge.className = "status " + ({running: "good", error: "bad"}[watcher.state] || "waiting");
  $("watch-path").value = watcher.path || "";
  $("watch-destination").value = watcher.destination || "";
  const parentLink = $("watch-open-parent");
  const parentUrl = globusLink({collection_id: state?.settings?.destination_collection, globus_path: watcher.destination});
  parentLink.classList.toggle("hidden", !parentUrl);
  if (parentUrl) parentLink.href = parentUrl;
  else parentLink.removeAttribute("href");
  $("watch-path").placeholder = "No folder configured";
  $("watch-destination").placeholder = "No destination configured";
  $("choose-watch-folder").disabled = choosingWatchFolder || watcher.state === "switching" || watcher.state === "unavailable";

  let policy = "";
  if (watcher.path && watcher.detection === "markers") {
    policy = "A job is ready for upload when its completion marker appears.";
  } else if (watcher.path && watcher.interval_seconds && watcher.quiet_seconds) {
    policy = `On first use, existing folders are skipped. New subfolders are checked every ${watcher.interval_seconds} s and uploaded after ${watcher.quiet_seconds} s without changes.`;
  }
  $("watch-policy").textContent = policy;
  const detail = watcher.detail || (watcher.state === "running" ? "Watching for new folders." : "");
  if ($("watch-detail").textContent !== detail) $("watch-detail").textContent = detail;
  $("watch-detail").classList.toggle("hidden", !detail);
  if (!Array.isArray(watcher.recent)) {
    $("watch-recent-section").classList.add("hidden");
    recentFolderSignature = "";
    return;
  }
  const recent = watcher.recent;
  const signature = JSON.stringify(recent);
  if (signature !== recentFolderSignature) {
    recentFolderSignature = signature;
    $("watch-recent-section").classList.toggle("hidden", !recent.length);
    $("watch-recent").replaceChildren(...recent.map((job) =>
      activityRow({...watcherActivity(job), title: job.folder})));
  }
}

function setAutoFolderBusy(busy) {
  const button = $("auto-choose-folder");
  button.setAttribute("aria-busy", String(busy));
  button.title = busy ? "Automatic folder transfer in progress." : "The watched folder is set in Settings.";
}

let checkingAutoFolder = false;
async function refreshAutoFolder() {
  if (checkingAutoFolder || document.hidden || !sessionKey || $("page-upload").classList.contains("hidden") ||
      typeof state?.watcher?.transfer_active !== "boolean") return;
  checkingAutoFolder = true;
  try {
    const status = await api("/api/auto-transfer-status");
    setAutoFolderBusy(status.transfer_active);
  } catch (_) { /* The regular state refresh also updates the indicator. */ }
  finally { checkingAutoFolder = false; }
}

async function refreshWatcher(force = false) {
  if (choosingWatchFolder || $("page-settings").classList.contains("hidden")) return;
  if (watcherRequest && !force) return;
  watcherRequest?.abort();
  const request = new AbortController();
  watcherRequest = request;
  try {
    const watcher = await api("/api/watcher", {signal: request.signal});
    if (!request.signal.aborted) {
      renderWatcher(watcher);
      if (state) renderActivity(state.activity, watcher.recent);
    }
  } catch (error) {
    if (!request.signal.aborted) {
      const detail = error.status === 404 ? "Close the Bridge launcher, then open Start_Web_Bridge.cmd to load the updated settings." : error.message;
      renderWatcher({state: "unavailable", detail});
    }
  } finally {
    if (watcherRequest === request) watcherRequest = null;
  }
}

bind("choose-watch-folder", async () => {
  choosingWatchFolder = true;
  $("choose-watch-folder").disabled = true;
  watcherRequest?.abort();
  try {
    await action("choose_watch_folder");
  } finally {
    choosingWatchFolder = false;
    await refreshWatcher(true);
  }
});

function settingsToForm() {
  for (const field of $("settings-form").elements) if (field.name && field.name in state.settings) field.value = state.settings[field.name];
  $("upload-username").value = state.settings.username;
  routeFields();
}
function routeFields() {
  const ssh = route === "ssh";
  all("[data-route]").forEach((button) => { button.classList.toggle("selected", button.dataset.route === route); button.setAttribute("aria-pressed", button.dataset.route === route); });
  $("username-field").classList.toggle("hidden", !ssh);
  $("login-globus").classList.toggle("hidden", ssh);
  $("upload-parent").value = state?.settings[ssh ? "ssh_folder" : "destination_folder"] || "";
  $("route-note").textContent = ssh ? "Use the VT network or approved VPN. SSH authentication opens in your computer's native terminal; passwords are never entered on this page." : "Globus Connect Personal must be running on this computer. Set this computer's source collection in Settings. Checksum verification is requested for the transfer.";
  clearPreview();
}
all("[data-route]").forEach((button) => button.addEventListener("click", () => { route = button.dataset.route; routeFields(); }));
function clearPreview() { preview = null; $("upload-review").classList.add("hidden"); $("upload-confirm").checked = false; }
$("upload-parent").addEventListener("input", clearPreview);
$("upload-username").addEventListener("input", clearPreview);
function bytes(number) {
  if (number < 1024) return `${number} B`;
  const power = Math.min(4, Math.floor(Math.log(number) / Math.log(1024)));
  return `${(number / (1024 ** power)).toFixed(1)} ${["B", "KB", "MB", "GB", "TB"][power]}`;
}
async function choose(kind, button) {
  const result = await action("choose_source", {kind}, button);
  if (result.cancelled) return;
  selected = result; clearPreview();
  $("source-title").textContent = result.source.replace(/\\/g, "/").split("/").pop();
  $("source-info").textContent = `${result.files} file${result.files === 1 ? "" : "s"} · ${bytes(result.bytes)} · Selected, not uploaded`;
  $("source-path").textContent = result.source; $("source-path").classList.remove("hidden");
  $("review-upload").disabled = false;
}
bind("choose-folder", () => choose("folder", $("choose-folder")));
bind("choose-file", () => choose("file", $("choose-file")));
bind("login-globus", () => action("globus_login", {}, $("login-globus")));
bind("review-upload", async () => {
  if (!selected) return;
  preview = await action("preview_upload", {selection_id: selected.selection_id, route, parent: $("upload-parent").value, username: $("upload-username").value}, $("review-upload"));
  $("preview-destination").textContent = preview.destination;
  $("preview-size").textContent = `${preview.info.files} files · ${bytes(preview.info.bytes)}`;
  $("preview-details").textContent = preview.details;
  $("upload-review").classList.remove("hidden");
});
bind("discard-preview", clearPreview);
bind("confirm-upload", async () => {
  if (!$("upload-confirm").checked) { notify("Confirm that acquisition is complete and review the replacement warning first.", "error"); return; }
  if (!preview) return;
  try {
    await action("upload", {preview_id: preview.preview_id, confirmed: true}, $("confirm-upload"));
    showPage("activity");
  } finally { clearPreview(); }
});

function openRegistration(target = engine) {
  $("register-catalog").value = target;
  $("register-dialog").showModal();
}
bind("register-existing", () => openRegistration(route === "ssh" ? "sql" : "globus"));
bind("register-from-find", () => openRegistration());
function fillDraft(result) {
  if (result.cancelled) return;
  const doc = result.document;
  receiptId = result.receipt_id || null;
  $("reg-title").value = doc.title || "";
  $("reg-path").value = doc.arc_path || doc.data_path || "";
  $("reg-sample").value = doc.sample_id || "";
  $("reg-instrument").value = doc.instrument || "";
  $("reg-time").value = doc.acquired_utc || "";
  $("reg-session").value = doc.session_id || "";
  $("reg-metadata").value = JSON.stringify(doc.metadata || {}, null, 2);
  $("reg-simulation").value = doc.is_simulation === null || doc.is_simulation === undefined ? "" : String(doc.is_simulation);
  $("reg-sha").value = "";
  $("register-confirm").checked = false;
  $("draft-note").textContent = receiptId ? "Draft from a saved receipt. It is historical evidence, not a fresh ARC verification. Review details before saving." : "Manually confirmed location. No fresh remote verification is implied.";
}
function detachReceipt() {
  receiptId = null;
  $("register-confirm").checked = false;
  for (const field of ["reg-sample", "reg-instrument", "reg-session", "reg-time", "reg-sha"]) $(field).value = "";
  $("reg-metadata").value = "{}";
  $("reg-simulation").value = "";
  $("draft-note").textContent = "Path changed. Old receipt, sample, instrument, time, hash, and extra metadata cleared. Check the experiment name and confirm this location.";
}
$("reg-path").addEventListener("input", detachReceipt);
function registrationArgs() {
  let metadata;
  try { metadata = JSON.parse($("reg-metadata").value || "{}"); } catch (_) { throw new Error("Extra metadata must be valid JSON."); }
  return {title: $("reg-title").value, arc_path: $("reg-path").value, sample_id: $("reg-sample").value,
    instrument: $("reg-instrument").value, session_id: $("reg-session").value, acquired_utc: $("reg-time").value,
    is_simulation: $("reg-simulation").value === "" ? null : $("reg-simulation").value === "true",
    metadata, receipt_id: receiptId, sha256: $("reg-sha").value, confirmed: $("register-confirm").checked};
}
bind("latest-ssh", async () => fillDraft(await action("latest_receipt", {kind: "ssh"}, $("latest-ssh"))));
bind("latest-globus", async () => fillDraft(await action("latest_receipt", {kind: "globus"}, $("latest-globus"))));
bind("import-metadata", async () => fillDraft(await action("import_metadata", {}, $("import-metadata"))));
$("register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const target = $("register-catalog").value;
    await action(target === "sql" ? "sql_register" : "search_register", registrationArgs(), event.submitter);
    $("register-dialog").close();
    $("register-confirm").checked = false;
    showPage(target === "sql" ? "find" : "activity");
  } catch (error) { notify(error.message, "error"); }
});
bind("preview-metadata", async () => {
  try { showDetails("Metadata preview · not yet registered", await action("metadata_preview", registrationArgs(), $("preview-metadata"))); }
  catch (error) { notify(error.message, "error"); }
});

async function browse(path) {
  const result = await action("arc_browse", {path});
  browsePath = result.path; $("browse-path").value = browsePath;
  const container = $("browse-items"); container.replaceChildren();
  for (const item of result.items) {
    const row = document.createElement("div"); row.className = "browse-item";
    const name = document.createElement("span"); name.className = "browse-name";
    const type = document.createElement("span"); type.textContent = item.type === "dir" ? "FOLDER" : "FILE";
    name.append(type, document.createTextNode(item.name)); row.append(name);
    const buttons = document.createElement("div"); buttons.className = "button-row";
    const path = browsePath.replace(/\/$/, "") + "/" + item.name;
    if (item.type === "dir") buttons.append(dynamicButton("Open", () => browse(path)));
    buttons.append(dynamicButton("Use", () => selectRemote(path)));
    row.append(buttons); container.append(row);
  }
  if (!result.items.length) container.textContent = "This folder is empty.";
  if (result.truncated) { const note = document.createElement("p"); note.textContent = "Listing is truncated. Use a more specific path or Globus File Manager."; container.append(note); }
}
function selectRemote(path) {
  if (path === "/pcl_photonics") { notify("Select a dataset inside the project, not the project root.", "error"); return; }
  $("reg-path").value = "/projects" + path;
  $("reg-title").value = path.split("/").pop();
  detachReceipt(); $("browse-dialog").close();
}
bind("browse-arc", async () => { $("browse-dialog").showModal(); await browse(browsePath); });
$("browse-form").addEventListener("submit", (event) => { event.preventDefault(); browse($("browse-path").value).catch(() => {}); });
bind("browse-up", () => browse(browsePath === "/pcl_photonics" ? browsePath : browsePath.slice(0, browsePath.lastIndexOf("/"))));
bind("select-current", () => selectRemote(browsePath));

all("[data-engine]").forEach((button) => button.addEventListener("click", () => {
  engine = button.dataset.engine; searchOffset = 0;
  all("[data-engine]").forEach((element) => { element.classList.toggle("selected", element === button); element.setAttribute("aria-pressed", element === button); });
  $("catalog-description").textContent = engine === "sql" ? "Local SQLite catalog. Independent of Globus Search." : "Hosted Globus Search index. Results respect your Globus identity and group visibility.";
  $("open-sql").classList.toggle("hidden", engine !== "sql");
  $("agent-panel").classList.toggle("hidden", engine !== "globus");
  $("agent-answer-card").classList.add("hidden");
  $("agent-consent").checked = false;
  $("results").replaceChildren(emptyState("Search this catalog", "Enter a keyword, or leave the search blank to list visible records."));
  clearSelectedRecord();
  $("result-count").textContent = "—"; $("pagination").classList.add("hidden"); $("export-results").disabled = true;
}));
function emptyState(title, text) {
  const element = document.createElement("div"); element.className = "empty-state";
  const h = document.createElement("h3"); h.textContent = title;
  const p = document.createElement("p"); p.textContent = text;
  element.append(h, p); return element;
}
function dynamicButton(text, handler, style = "") {
  const button = document.createElement("button"); button.className = "button compact " + style;
  button.textContent = text; button.addEventListener("click", () => Promise.resolve().then(handler).catch((error) => notify(error.message, "error")));
  return button;
}
function trustedGlobusUrl(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    const path = url.searchParams.get("origin_path");
    if (url.origin !== "https://app.globus.org" || url.pathname !== "/file-manager" || url.username || url.password || url.hash ||
        url.searchParams.get("origin_id") !== "8e804f3a-5bac-4b6d-9836-bcd5b9c133ec" ||
        typeof path !== "string" || (path !== "/pcl_photonics" && !path.startsWith("/pcl_photonics/")) ||
        path.split("/").includes("..") || /[\x00-\x1f\\]/.test(path)) return null;
    return url.href;
  } catch (_) { return null; }
}
function globusLink(row) {
  if (row.location_evidence === "demo_only" || row.transport === "demo") return null;
  const archived = row.pcl_schema === "pcl-agent-file-v1";
  let path = row.globus_path || row.data_path || (archived ? row.archive_path : null);
  const collection = row.collection_id || (archived ? row.archive_collection : null);
  if (collection !== "8e804f3a-5bac-4b6d-9836-bcd5b9c133ec" || typeof path !== "string" || !path.startsWith("/pcl_photonics/") || path.split("/").includes("..") || /[\x00-\x1f\\]/.test(path)) return null;
  if (archived || (row.data_type || row.metadata?.data_type) === "file") path = path.slice(0, path.lastIndexOf("/"));
  return trustedGlobusUrl("https://app.globus.org/file-manager?" + new URLSearchParams({origin_id: collection, origin_path: path}));
}
function globusAnchor(url, label = "Open in Globus", style = "") {
  const safe = trustedGlobusUrl(url);
  if (!safe) return null;
  const link = document.createElement("a");
  link.href = safe; link.target = "_blank"; link.rel = "noopener noreferrer";
  link.className = "button compact " + style; link.textContent = label;
  return link;
}
function table(headers, rows, onSelect = null) {
  const wrap = document.createElement("div"); wrap.className = "table-wrap";
  const element = document.createElement("table"); const head = document.createElement("thead"), tr = document.createElement("tr");
  for (const header of headers) { const th = document.createElement("th"); th.textContent = header; th.scope = "col"; tr.append(th); }
  head.append(tr); element.append(head); const body = document.createElement("tbody");
  for (const [index, cells] of rows.entries()) { const tr = document.createElement("tr"); for (const cell of cells) { const td = document.createElement("td"); cell instanceof Node ? td.append(cell) : td.textContent = String(cell ?? "—"); tr.append(td); }
    if (onSelect) { tr.tabIndex = 0; tr.className = "selectable-record"; tr.setAttribute("aria-label", "Select record " + (index + 1));
      const select = () => { body.querySelectorAll("tr").forEach(item => item.classList.remove("selected-record")); tr.classList.add("selected-record"); onSelect(index); };
      tr.addEventListener("click", select); tr.addEventListener("keydown", event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); select(); } }); }
    body.append(tr); }
  element.append(body); wrap.append(element); return wrap;
}
function clearSelectedRecord() {
  const pane = $("selected-record"); pane.className = "record-placeholder";
  pane.textContent = "Select a search result to view its details.";
}
function showSelectedRecord(row) {
  const pane = $("selected-record"); pane.className = "record-details"; pane.replaceChildren();
  const entries = [["Experiment", row.title || row.filename || row.session_id || "Untitled record"],
    ["Sample", row.sample_id], ["Instrument", row.instrument],
    ["ARC location", row.member_path || row.arc_path || row.data_path || row.archive_path],
    ["Session", row.session_id || row.archive_id], ["Location evidence", row.location_evidence || "Not specified"]];
  const dl = document.createElement("dl");
  for (const [label, value] of entries) { const dt = document.createElement("dt"); dt.textContent = label; const dd = document.createElement("dd"); dd.textContent = value || "—"; dl.append(dt, dd); }
  pane.append(dl);
  const buttons = document.createElement("div"); buttons.className = "record-actions";
  const open = globusAnchor(globusLink(row), row.pcl_schema === "pcl-agent-file-v1" ? "Open archive in Globus" : "Open in Globus", "primary");
  if (open) buttons.append(open);
  buttons.append(dynamicButton("View JSON", () => showDetails("Experiment record", row)));
  if (row.arc_path && row.location_evidence !== "demo_only") buttons.append(dynamicButton("Check ARC", async () => {
    if (confirm("Run a read-only SSH existence/readability check? Authentication opens in a native terminal. This is not a checksum check.")) {
      await action("ssh_check", {arc_path: row.arc_path, username: state.settings.username, confirmed: true}); showPage("activity");
    }
  }));
  pane.append(buttons);
}
async function searchRecords(offset = 0) {
  const query = offset === 0 ? $("search-query").value : lastSearch;
  const result = await action(engine === "sql" ? "sql_search" : "search_query", {query, offset});
  lastSearch = query; searchOffset = offset;
  resultRows = result.rows.map((row) => row.content ? {...row.content, subject: row.subject} : row);
  clearSelectedRecord();
  $("result-count").textContent = engine === "sql" ? `${resultRows.length} shown · up to 100` : `${resultRows.length} shown · ${result.total} subjects`;
  $("export-results").disabled = resultRows.length === 0;
  if (!resultRows.length) { $("results").replaceChildren(emptyState("No matching records", "Try another keyword, check your selected catalog, or register the metadata first.")); }
  else {
    const rows = resultRows.map((row) => {
      const title = document.createElement("div"); const strong = document.createElement("strong"); strong.textContent = row.title || row.filename || row.session_id || "Untitled record";
      const sub = document.createElement("span"); sub.className = "subtle"; sub.textContent = row.session_id || row.archive_id || ""; title.append(strong, sub);
      const path = document.createElement("code"); path.textContent = row.member_path || row.arc_path || row.data_path || "";
      return [title, row.sample_id || "—", row.instrument || "—", path];
    });
    $("results").replaceChildren(table(["EXPERIMENT / SESSION", "SAMPLE", "INSTRUMENT", "ARC DATA LOCATION"], rows, index => showSelectedRecord(resultRows[index])));
  }
  $("pagination").classList.toggle("hidden", engine !== "globus");
  $("previous-page").disabled = offset === 0;
  $("next-page").disabled = !result.has_next || offset >= 9950;
  $("page-info").textContent = `Subjects ${offset + 1}–${Math.min(offset + 50, result.total || 0)}`;
}
$("search-form").addEventListener("submit", (event) => { event.preventDefault(); searchRecords().catch(() => {}); });
bind("previous-page", () => searchRecords(Math.max(0, searchOffset - 50)));
bind("next-page", () => searchRecords(searchOffset + 50));
function renderAgentStatus(status) {
  $("agent-state").textContent = status?.message || "Agent has not been checked.";
  $("ask-agent").disabled = agentBusy || !status?.ready;
  $("agent-reports").disabled = !status?.report_ready;
  if (!status?.report_ready) $("agent-reports").checked = false;
}
bind("check-agent", async () => renderAgentStatus(await action("agent_status", {}, $("check-agent"))));
bind("ask-agent", async () => {
  if (!$("agent-consent").checked) { notify("Confirm sending your question and authorized evidence to VT ARC first.", "error"); return; }
  if (!$("agent-question").value.trim()) { notify("Enter a question for PclAgent.", "error"); return; }
  const query = $("search-query").value, question = $("agent-question").value;
  $("agent-answer-card").classList.add("hidden");
  agentBusy = true;
  let result;
  try {
    result = await action("rag_search", {query, question, include_reports: $("agent-reports").checked, confirmed: true}, $("ask-agent"));
  } finally {
    agentBusy = false; renderAgentStatus(state?.agent_status);
  }
  // Switching routes or changing the question must not display an old answer
  // as if it came from the current SQL/search context.
  if (engine !== "globus" || query !== $("search-query").value || question !== $("agent-question").value) return;
  $("agent-answer").textContent = result.answer;
  $("agent-model").textContent = result.model_called ? result.model : "No model call";
  $("agent-warnings").textContent = (result.warnings || []).join(" ");
  $("agent-sources").replaceChildren();
  for (const source of result.evidence || []) {
    const item = document.createElement("div"); item.className = "agent-source";
    const label = document.createElement("strong"); label.textContent = `[${source.label}] ${source.title}`;
    const path = document.createElement("code"); path.textContent = source.location;
    item.append(label, path);
    const link = globusAnchor(source.open_url, "Open in Globus"); if (link) item.append(link);
    $("agent-sources").append(item);
  }
  $("agent-answer-card").classList.remove("hidden");
});
for (const id of ["search-query", "agent-question"]) $(id).addEventListener("input", () => {
  $("agent-answer-card").classList.add("hidden"); $("agent-consent").checked = false;
});
function downloadJSON(document, filename) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(document, null, 2)], {type: "application/json"}));
  const link = document.createElement("a"); link.href = url; link.download = filename; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}
function showDetails(title, value) { detailDocument = value; $("details-title").textContent = title; $("details-content").textContent = JSON.stringify(value, null, 2); if (!$("details-dialog").open) $("details-dialog").showModal(); }
bind("download-details", () => downloadJSON(detailDocument, "pcl-record.json"));
bind("export-results", () => downloadJSON(resultRows, "pcl-search-results.json"));
bind("open-sql", () => $("sql-dialog").showModal());
bind("run-sql", async () => {
  const result = await action("sql_query", {statement: $("sql-statement").value}, $("run-sql"));
  $("sql-results").replaceChildren(table(result.columns, result.rows.map((row) => result.columns.map((name) => typeof row[name] === "object" && row[name] !== null ? JSON.stringify(row[name]) : row[name]))));
  const info = document.createElement("p"); info.className = "subtle"; info.textContent = `${result.rows.length} rows${result.truncated ? " · truncated at 200" : ""}`; $("sql-results").append(info);
});

function statusClass(value) {
  return ["SUCCEEDED", "INDEXED", "TRANSFER_SUCCEEDED", "ARC_PATH_READABLE", "COMPLETED"].includes(value) ? "good" : /FAIL|INTERRUPT|ERROR|UNCERTAIN/.test(value) ? "bad" : "waiting";
}
function watcherActivity(job) {
  const labels = {WAITING: "Waiting for files to settle", READY: "Ready", SUBMITTING: "Submitting", ACTIVE: "Active",
    TRANSFERRED: "Registering", DONE: "SUCCEEDED", FAILED: "FAILED", REVIEW: "Needs review"};
  const item = {...job.receipt, kind: "auto", folder: job.folder, job_id: job.job_id, error: job.error};
  const url = trustedGlobusUrl(item.open_url);
  if (url) item.destination_path = new URL(url).searchParams.get("origin_path").replace(/\/$/, "");
  item.title = item.title || job.folder;
  item.state = ["REVIEW", "FAILED", "TRANSFERRED"].includes(job.stage) ? labels[job.stage] :
    (item.state || labels[job.stage] || job.stage);
  return item;
}

function activityRow(item) {
  const row = document.createElement("article"); row.className = "activity-item";
  const main = document.createElement("div"); main.className = "activity-main";
  const badge = document.createElement("span"); badge.className = "status " + statusClass(item.state); badge.textContent = item.state;
  const title = document.createElement("div"); title.className = "activity-title"; title.textContent = item.title;
  if (item.destination_path && item.destination_path !== item.title) title.title = item.destination_path;
  else if (item.folder && item.folder !== item.title) title.title = item.folder;
  const meta = document.createElement("div"); meta.className = "activity-meta"; meta.textContent = `${{ssh: "SSH / SCP", globus: "Globus Transfer", auto: "Auto Transfer", search: "Globus Search", metadata: "Imported metadata"}[item.kind] || item.kind}${item.task_id ? " · " + item.task_id : ""}`;
  main.append(badge, title, meta);
  if (item.error) {
    const detail = document.createElement("p"); detail.className = "subtle"; detail.textContent = item.error; main.append(detail);
  }
  row.append(main);
  if (!item.id) return row;
  const buttons = document.createElement("div"); buttons.className = "button-row activity-actions";
  const open = globusAnchor(item.open_url, "Open in Globus", "primary");
  if (open) buttons.append(open);
  buttons.append(dynamicButton("Receipt", async () => showDetails("Saved task receipt", await action("record", {id: item.id}))));
  if (["ssh", "globus", "search"].includes(item.kind) || (item.kind === "auto" && item.task_id)) buttons.append(dynamicButton("Check status", async () => { const result = await action("task_check", {id: item.id}); showDetails("Task status", result); }));
  if (["SUCCEEDED", "TRANSFER_SUCCEEDED", "INDEXED"].includes(item.state)) buttons.append(dynamicButton("Register details", async () => {
    fillDraft(await action("receipt_draft", {id: item.id})); openRegistration(item.kind === "ssh" ? "sql" : "globus");
  }));
  if (["globus", "auto"].includes(item.kind) && item.task_id) {
    buttons.append(dynamicButton("Events", async () => showDetails("Globus task events", await action("task_events", {id: item.id}))));
    if (item.kind === "globus" && ["SUBMITTED", "ACTIVE", "INACTIVE"].includes(item.state)) buttons.append(dynamicButton("Request cancel", async () => {
      if (confirm("Request cancellation of this saved Globus transfer? Partial remote files are retained. Check status again to confirm it has stopped.")) showDetails("Cancellation requested", await action("task_cancel", {id: item.id, confirmed: true}));
    }));
  }
  if (item.kind === "globus" && ["SUBMITTING", "SUBMISSION_UNCERTAIN"].includes(item.state)) buttons.append(dynamicButton("Retry SAME submission", async () => {
    if (confirm("Retry the SAME saved Globus submission ID? No new transfer ID will be allocated. Inspect Globus Activity first if unsure.")) await action("task_retry", {id: item.id, confirmed: true});
  }));
  row.append(buttons);
  return row;
}

function renderActivity(history = [], recent = []) {
  const entries = new Map();
  const missingReceipts = [];
  function transferKey(item) {
    if (["globus", "auto"].includes(item.kind) && item.task_id) return "transfer:" + item.task_id;
    return item.id || item.job_id || "folder:" + item.folder;
  }
  for (const item of history) {
    const key = transferKey(item);
    if (!entries.has(key) || item.kind === "auto") entries.set(key, item);
  }
  // Older Bridge sessions only list automatic receipts in the watcher snapshot.
  // Jobs still waiting for a receipt also arrive there first.
  for (const job of recent) {
    if (job.stage === "DONE" && !job.receipt?.id) {
      if (!history.some((row) => row.kind === "auto" && (row.folder === job.folder || (job.task_id && row.task_id === job.task_id)))) {
        missingReceipts.push(job.folder);
      }
      continue;
    }
    const item = watcherActivity(job);
    const key = transferKey(item);
    if (!entries.has(key) || entries.get(key).kind === "globus") entries.set(key, item);
  }
  const timeOf = (item) => item.activity_time ?? (item.mtime || Date.parse(item.updated) / 1000 ||
    (item.kind === "auto" && !item.id && statusClass(item.state) === "waiting" ? Infinity : 0));
  const rows = [...entries.values()].sort((a, b) => timeOf(b) - timeOf(a));
  $("activity-count").textContent = rows.length;
  const signature = JSON.stringify([rows, missingReceipts]);
  if (signature === activitySignature) return;
  const list = $("activity-list");
  list.replaceChildren(...rows.map((item) => {
    if (item.kind !== "auto" || !item.folder || !item.destination_path) return activityRow(item);
    // Older receipts used a UUID as the final directory. Keep that real link
    // and show the destination parent with the original folder name in Activity.
    const path = item.destination_path;
    const title = path.slice(0, path.lastIndexOf("/") + 1) + item.folder;
    return activityRow({...item, title});
  }));
  if (missingReceipts.length) {
    const note = document.createElement("p");
    note.className = "subtle";
    note.textContent = "This session could not load full receipts for " + missingReceipts.join(", ") +
      ". Close the Bridge launcher and reopen Start_Web_Bridge.cmd to reload saved receipts.";
    list.append(note);
  } else if (!rows.length) {
    list.append(emptyState("No activity yet", "Uploads and registrations appear here."));
  }
  activitySignature = signature;
}
async function refresh() {
  state = await api("/api/state");
  if ($("page-settings").classList.contains("hidden")) {
    renderWatcher(state.watcher || {state: "unavailable", detail: "Restart Start_Web_Bridge.cmd to load automatic upload status."});
  }
  renderAgentStatus(state.agent_status);
  $("auth-state").textContent = state.logged_in ? "Globus signed in for this backend session. Tokens stay in memory; individual resources may request additional consent." : "Not signed in in this backend session. Tokens stay in memory and are not saved to the project.";
  renderActivity(state.activity, state.watcher?.recent);
  $("job-list").replaceChildren();
  for (const job of [...state.jobs].reverse().slice(0, 20)) {
    const row = document.createElement("div"); row.className = "job-row";
    const name = document.createElement("span"); name.textContent = job.action.replaceAll("_", " ");
    const badge = document.createElement("span"); badge.className = "status " + statusClass(job.state); badge.textContent = job.state;
    row.append(name, badge); $("job-list").append(row);
  }
}
bind("refresh-activity", () => action("history_refresh", {}, $("refresh-activity")));
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault(); const values = Object.fromEntries(new FormData(event.target));
  try { await action("save_settings", values, event.submitter); settingsToForm(); } catch (_) { /* notification is shown by action */ }
});
async function databaseStatus(start, button) {
  const result = await action(start ? "sql_start" : "sql_status", {}, button);
  $("sql-state").textContent = `${result.database} · ${result.records} records · SQLite ready`;
}
bind("start-sql", () => databaseStatus(true, $("start-sql")));
bind("check-sql", () => databaseStatus(false, $("check-sql")));
bind("backup-sql", async () => showDetails("Local SQLite backup", await action("sql_backup", {}, $("backup-sql"))));
bind("authorize-search", () => action("globus_login", {search: true}, $("authorize-search")));
bind("logout", () => action("globus_logout", {}, $("logout")));
async function indexAction(name, button) {
  const result = await action(name, {}, button); $("index-status").textContent = JSON.stringify(result, null, 2); $("index-status").classList.remove("hidden");
}
bind("check-index", () => indexAction("search_index_check", $("check-index")));
bind("list-indexes", () => indexAction("search_indexes", $("list-indexes")));
bind("create-index", async () => {
  if (!confirm("Create a NEW trial Search index? This is not durable storage. Existing indexes will remain unchanged. Avoid creating duplicates.")) return;
  const result = await action("search_index_create", {name: $("new-index-name").value, confirmed: true}, $("create-index"));
  settingsToForm(); $("index-status").textContent = JSON.stringify(result, null, 2); $("index-status").classList.remove("hidden");
});

async function start() {
  try { await refresh(); settingsToForm(); }
  catch (error) { $("session-error").textContent = error.message; $("session-error").classList.remove("hidden"); }
  setInterval(refreshAutoFolder, 1000);
  setInterval(() => {
    if (document.hidden || !sessionKey) return;
    if (!$("page-settings").classList.contains("hidden")) refreshWatcher();
    else refresh().catch(() => {});
  }, 5000);
}
start();
// Automatically check Globus transfer status while the page is open.
// This checks an existing task; it never submits a new upload.
let autoStatusBusy = false;
let lastAutoStatusWarning = 0;

setInterval(async () => {
  // Only check while the page is visible and this Bridge session is signed in.
  if (
    autoStatusBusy ||
    document.hidden ||
    !sessionKey ||
    !state?.logged_in ||
    !Array.isArray(state.activity)
  ) {
    return;
  }

  // Avoid adding background work while another Bridge action is running.
  if (
    Array.isArray(state.jobs) &&
    state.jobs.some((job) => ["QUEUED", "RUNNING"].includes(job.state))
  ) {
    return;
  }

  // Only check a Globus transfer that has an existing task ID.
  const item = state.activity.find(
    (entry) =>
      entry.kind === "globus" &&
      entry.task_id &&
      ["SUBMITTED", "ACTIVE", "INACTIVE"].includes(entry.state)
  );

  if (!item) return;

  autoStatusBusy = true;

  try {
    // Ask the existing backend to check this task.
    const receipt = await api("/api/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "task_check",
        args: { id: item.id }
      })
    });

    let completed = false;
    const deadline = Date.now() + 60000;

    while (Date.now() < deadline) {
      const job = await api(
        `/api/job?id=${encodeURIComponent(receipt.job_id)}`
      );

      if (job.state === "FAILED") {
        throw new Error(job.error || "Status check failed.");
      }

      if (job.state === "SUCCEEDED") {
        completed = true;
        break;
      }

      await sleep(800);
    }

    if (!completed) {
      throw new Error("Status check timed out.");
    }

    // Reload the saved state returned by the backend.
    await refresh();
  } catch (error) {
    // Keep the last known state; never assume the upload succeeded.
    // Limit warnings so the page does not repeatedly interrupt the user.
    if (Date.now() - lastAutoStatusWarning > 60000) {
      lastAutoStatusWarning = Date.now();
      notify(
        "Automatic status check failed. Use Check status or verify in Globus Activity.",
        "error"
      );
    }
  } finally {
    autoStatusBusy = false;
  }
}, 10000);
