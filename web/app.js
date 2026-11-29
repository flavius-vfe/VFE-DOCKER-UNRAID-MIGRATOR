const state = {
  csrf: "",
  servers: [],
  containers: [],
  selectedContainerId: "",
  analysis: null,
  preflight: null,
  plan: null,
  currentView: "dashboard",
  jobTimer: null,
  currentJobRef: null,
  destinationImages: [],
};

const $ = (id) => document.getElementById(id);
const qsa = (selector) => [...document.querySelectorAll(selector)];

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function imageHasExplicitVersion(reference) {
  const value = String(reference || "").trim();
  if (value.includes("@")) return true;
  return value.split("/").pop().includes(":");
}

function imageRepository(reference) {
  let value = String(reference || "").trim();
  if (!value || value.startsWith("sha256:")) return "";
  value = value.split("@", 1)[0];
  const slash = value.lastIndexOf("/");
  const prefix = slash >= 0 ? value.slice(0, slash + 1) : "";
  let final = slash >= 0 ? value.slice(slash + 1) : value;
  const colon = final.lastIndexOf(":");
  if (colon >= 0) final = final.slice(0, colon);
  return `${prefix}${final}`;
}

function updateSourceImageExamples() {
  const source = state.analysis?.container?.image || "qmcgaw/gluetun";
  const repository = imageRepository(source) || "qmcgaw/gluetun";
  $("configuredSourceExample").textContent = source;
  $("latestSourceExample").textContent = `${repository}:latest`;
  $("stableSourceExample").textContent = `${repository}:stable`;
}

const imageModeLabels = {
  pull_configured: "Pull configured source reference",
  pull_latest: "Pull source repository :latest",
  pull_stable: "Pull source repository :stable",
  pull_source: "Pull exact source tag or digest",
  pull_custom: "Pull a custom tag from registry",
  existing: "Use image already on destination",
  transfer: "Transfer exact source image",
};

function selectedImageMode() {
  return document.querySelector('input[name="imageMode"]:checked')?.value || "transfer";
}

function setImageMode(mode) {
  if (["pull_latest","pull_stable","pull_source","pull_custom"].includes(mode)) $("advancedImageOptions").open = true;
  const radio = document.querySelector(`input[name="imageMode"][value="${mode}"]`);
  if (radio) radio.checked = true;
  updateImageModeUI();
}

function updateImageModeUI() {
  const mode = selectedImageMode();
  $("customImageRow").classList.toggle("hidden", mode !== "pull_custom");
  $("existingImageRow").classList.toggle("hidden", mode !== "existing");
  const source = state.analysis?.container?.image || "source image";
  const repository = imageRepository(source);
  const hints = {
    pull_configured: imageHasExplicitVersion(source)
      ? `The destination will pull the configured source reference ${source}.`
      : `The configured reference ${source} has no tag, so the safe pull target is ${repository || source}:latest. Docker has no separate untagged registry object.`,
    pull_latest: `The destination will pull ${repository || source}:latest.`,
    pull_stable: `The destination will pull ${repository || source}:stable. This fails clearly when the repository does not publish a stable tag.`,
    pull_source: imageHasExplicitVersion(source)
      ? `The destination will pull exactly ${source}.`
      : "This option requires an explicit source tag or digest. Choose a repository quick option, custom tag, or exact image transfer.",
    pull_custom: "Enter one explicit tag or digest. The migrator will never request all tags.",
    existing: "The selected image must already exist on the destination server.",
    transfer: "Safest for untagged, private, removed, or locally built images.",
  };
  $("imageModeHint").textContent = hints[mode] || "";
}

let imageCheckSequence = 0;
let imageCheckResults = {};
let imageCheckKey = "";
function imageContextKey() {
  return JSON.stringify([$("sourceServer").value,$("destinationServer").value,state.analysis?.container?.id,$("customImageReference").value.trim(),$("existingImageReference").value.trim()]);
}
function renderImageAvailability(mode, item) {
  const el = document.querySelector('[data-image-status="'+mode+'"]');
  if (!el) return;
  const labels = {local:"Available locally",available:"Registry manifest found",missing:"Not found",authentication:"Authentication required",unreachable:"Registry unreachable or check failed",invalid:"Invalid reference",checking:"Checking…",unknown:"Not checked"};
  el.textContent = (labels[item?.status] || "Not checked") + (item?.reference && mode !== "transfer" ? " · "+item.reference : "");
  el.className = "image-availability " + (["local","available"].includes(item?.status)?"good": ["missing","invalid"].includes(item?.status)?"bad":"muted");
  const radio = document.querySelector('input[name="imageMode"][value="'+mode+'"]');
  if (radio) {
    radio.disabled = ["missing","invalid","authentication","unreachable","checking","unknown"].includes(item?.status) && !["existing","pull_custom"].includes(mode);
    const card = radio.closest(".image-mode-option");
    if(card) card.dataset.availability = item?.status || "unknown";
  }
}
async function loadDestinationImages(recommend = false) {
  const destination = $("destinationServer").value;
  const source = state.analysis?.container?.id;
  if (!destination) return;
  try {
    const payload = await api("/api/images?server_id="+encodeURIComponent(destination));
    if (destination !== $("destinationServer").value || source !== state.analysis?.container?.id) return;
    state.destinationImages = payload.images || [];
    $("destinationImageChoices").innerHTML = state.destinationImages.map(item=>'<option value="'+escapeHtml(item.reference)+'">'+escapeHtml(item.short_id || "")+'</option>').join("");
    $("destinationImagesHint").textContent = state.destinationImages.length+" installed image reference(s).";
    const match = state.destinationImages.find(item=>item.image_id===state.analysis?.container?.image_id);
    if (match && recommend && selectedImageMode()==="transfer") {
      $("existingImageReference").value = match.image_id;
      setImageMode("existing");
    }
  } catch(error) {
    $("destinationImagesHint").textContent = "Inventory unavailable: "+error.message;
  }
  if(recommend) await checkRegistryImages(true);
}
async function checkRegistryImages(recommend = false) {
  const container = state.analysis?.container;
  if(!container || !$("destinationServer").value) return;
  const seq=++imageCheckSequence, key=imageContextKey();
  imageCheckResults={}; imageCheckKey="";
  const modes=["transfer","pull_configured","pull_latest","pull_stable","pull_source","pull_custom","existing"];
  modes.forEach(mode=>renderImageAvailability(mode,{status:"checking"}));
  $("registryImageStatus").textContent="Checking source image, destination inventory and registry manifests…";
  $("checkRegistryImages").disabled = true;
  $("checkRegistryImages").textContent = "Checking images…";
  $("imageSourceServer").textContent="Source container — "+(serverById($("sourceServer").value)?.server_name || "");
  $("imageSourceReference").textContent=container.image || "";
  $("imageSourceDetail").textContent="Checking installed source image…";
  try {
    const result=await api("/api/image/check",{method:"POST",body:JSON.stringify({source_server_id:$("sourceServer").value,destination_server_id:$("destinationServer").value,container_id:container.id,source_image:container.image,custom_image:$("customImageReference").value.trim(),existing_image:$("existingImageReference").value.trim(),modes:modes.filter(m=>m!=="transfer")})});
    if(seq!==imageCheckSequence || key!==imageContextKey())return;
    imageCheckResults=result; imageCheckKey=key;
    modes.forEach(mode=>renderImageAvailability(mode,result[mode]||{status:"invalid"}));
    const source=result.transfer;
    $("imageSourceDetail").textContent=source?.status==="local"?"Local image confirmed · Installed size: "+formatBytes(source.size):"Source image unavailable";
    if(result.matching_destination?.status==="local") {
      $("destinationImagesHint").textContent="Identical source image ID found on destination. No transfer required.";
      if(recommend && selectedImageMode()==="transfer"){
        $("existingImageReference").value=result.matching_destination.reference;
        setImageMode("existing");
        imageCheckResults.existing=result.matching_destination;
        imageCheckKey=imageContextKey();
        renderImageAvailability("existing",imageCheckResults.existing);
      }
    }
    $("registryImageStatus").textContent=(result.errors?.length ? result.errors.join(" · ") + " · " : "") + "Checks completed. Registry manifests do not guarantee pull permissions or platform compatibility.";
  }catch(error){
    if(seq!==imageCheckSequence)return;
    modes.forEach(mode=>renderImageAvailability(mode,{status:"unknown"}));
    $("imageSourceDetail").textContent="Source verification could not complete";
    $("registryImageStatus").textContent="Image checks failed: "+error.message;
  } finally {
    if(seq===imageCheckSequence){ $("checkRegistryImages").disabled=false; $("checkRegistryImages").textContent="Check images"; }
  }
}
function formatBytes(value) {
  if (value === null || value === undefined) return "Unknown";
  let number = Number(value);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (number >= 1024 && unit < units.length - 1) { number /= 1024; unit += 1; }
  return `${number >= 10 || unit === 0 ? number.toFixed(0) : number.toFixed(1)} ${units[unit]}`;
}

function flash(message, type = "good") {
  const el = $("flash");
  el.textContent = message;
  el.className = `flash ${type}`;
  clearTimeout(flash.timer);
  flash.timer = setTimeout(() => el.classList.add("hidden"), 6000);
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json", ...(options.headers || {}) };
  if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  if (state.csrf && options.method && options.method !== "GET") headers["X-CSRF-Token"] = state.csrf;
  const response = await fetch(path, { credentials: "same-origin", ...options, headers });
  let payload = {};
  try { payload = await response.json(); } catch { payload = {}; }
  if (!response.ok) {
    const error = new Error(payload.error || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

function showLogin() {
  $("loginView").classList.remove("hidden");
  $("appView").classList.add("hidden");
}

function showApp() {
  $("loginView").classList.add("hidden");
  $("appView").classList.remove("hidden");
}

const titles = {
  dashboard: "Overview",
  migrate: "New migration",
  jobs: "Migration history",
  servers: "Servers & pairing",
  settings: "Settings",
};

function showView(name) {
  state.currentView = name;
  qsa(".view").forEach((item) => item.classList.toggle("active", item.id === `view-${name}`));
  qsa(".nav-link").forEach((item) => item.classList.toggle("active", item.dataset.view === name));
  $("pageTitle").textContent = titles[name] || name;
  document.querySelector(".sidebar").classList.remove("open");
  if (name === "backup") loadBackupContainers();
  if (name === "schedules") loadScheduleView();
  if (name === "backup-history") loadBackupHistory();
  if (name === "jobs") loadJobs();
  if (name === "servers") loadServers();
  if (name === "settings") loadSettings();
  if (name === "migrate") initializeWizard();
}

function localServer() { return state.servers.find((item) => item.local); }
function serverById(id) { return state.servers.find((item) => item.server_id === id); }

async function initialize() {
  try {
    const session = await api("/api/session");
    state.csrf = session.csrf;
    showApp();
    await loadEverything();
  } catch (error) {
    if (error.status === 401) showLogin();
    else { showLogin(); $("loginError").textContent = error.message; }
  }
}

async function loadEverything() {
  await Promise.all([loadServers(), loadJobs(false)]);
  renderDashboard();
}

async function loadServers() {
  try {
    const payload = await api("/api/servers");
    state.servers = payload.servers || [];
    renderServerCards();
    renderPairedServers();
    fillServerSelectors();
    const local = localServer();
    if (local) {
      $("localIdentity").innerHTML = `<strong>${escapeHtml(local.server_name)}</strong><small>${escapeHtml(local.lan_ip || "LAN IP not configured")}:${escapeHtml(local.web_port)}</small>`;
      $("connectionBadge").textContent = state.servers.filter((item) => item.connected).length > 1 ? "Servers connected" : "One server";
      $("connectionBadge").className = `badge ${state.servers.filter((item) => item.connected).length > 1 ? "good" : "warn"}`;
    }
  } catch (error) {
    $("connectionBadge").textContent = "Connection error";
    $("connectionBadge").className = "badge bad";
    flash(error.message, "bad");
  }
}

function renderServerCards() {
  const root = $("serverCards");
  if (!state.servers.length) { root.innerHTML = '<div class="panel muted">No server information available.</div>'; return; }
  root.innerHTML = state.servers.map((server) => `
    <article class="server-card">
      <div class="server-top">
        <div><p class="eyebrow">${server.local ? "THIS SERVER" : "PAIRED SERVER"}</p><h3>${escapeHtml(server.server_name)}</h3></div>
        <span class="badge ${server.connected ? "good" : "bad"}">${server.connected ? "Connected" : "Offline"}</span>
      </div>
      <div class="server-meta">
        <div><small>LAN address</small><strong>${escapeHtml(server.lan_ip || "Not configured")}:${escapeHtml(server.web_port || "")}</strong></div>
        <div><small>Docker</small><strong>${escapeHtml(server.docker_version || "Unknown")}</strong></div>
        <div><small>Containers</small><strong>${escapeHtml(server.container_count ?? "—")}</strong></div>
        <div><small>Transfer port</small><strong>${escapeHtml(server.rsync_port || "—")}</strong></div>
      </div>
    </article>`).join("");
}

function renderPairedServers() {
  const root = $("pairedServers");
  const peers = state.servers.filter((item) => !item.local);
  if (!peers.length) {
    root.innerHTML = '<div class="list-item"><div class="main"><strong>No paired server</strong><small>Generate a code on one server and add it from the other.</small></div></div>';
    return;
  }
  root.innerHTML = peers.map((peer) => `
    <div class="list-item">
      <div class="main"><strong>${escapeHtml(peer.server_name)}</strong><small>${escapeHtml(peer.url || `${peer.lan_ip}:${peer.web_port}`)} · ${peer.connected ? "Connected" : escapeHtml(peer.error || "Offline")}</small></div>
      <button class="secondary remove-peer" data-peer="${escapeHtml(peer.server_id)}">Remove</button>
    </div>`).join("");
  qsa(".remove-peer").forEach((button) => button.addEventListener("click", async () => {
    if (!confirm("Remove this pairing from this server?")) return;
    try {
      await api(`/api/peers/${button.dataset.peer}/delete`, { method: "POST", body: "{}" });
      flash("Pairing removed.");
      await loadServers();
    } catch (error) { flash(error.message, "bad"); }
  }));
}

function renderDashboard() {
  renderServerCards();
  renderRecentJobs();
}

function jobRefs() {
  try { return JSON.parse(localStorage.getItem("unraidMigratorJobRefs") || "[]"); }
  catch { return []; }
}

function saveJobRef(ref) {
  const refs = jobRefs().filter((item) => !(item.source_server_id === ref.source_server_id && item.job_id === ref.job_id));
  refs.unshift(ref);
  localStorage.setItem("unraidMigratorJobRefs", JSON.stringify(refs.slice(0, 50)));
}

async function loadJobs(render = true) {
  try {
    const localPayload = await api("/api/jobs");
    const localId = localServer()?.server_id;
    const jobs = (localPayload.jobs || []).map((job) => ({ ...job, source_server_id: localId }));
    const remoteRefs = jobRefs().filter((ref) => ref.source_server_id !== localId).slice(0, 20);
    const remoteJobs = await Promise.all(remoteRefs.map(async (ref) => {
      try { return { ...(await api(`/api/jobs/${ref.source_server_id}/${ref.job_id}`)), source_server_id: ref.source_server_id }; }
      catch { return null; }
    }));
    state.jobs = [...jobs, ...remoteJobs.filter(Boolean)].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
    if (render) renderJobs();
    renderRecentJobs();
  } catch (error) { if (render) flash(error.message, "bad"); }
}

function statusBadge(status) {
  const css = status === "completed" ? "good" : ["failed", "recovery_required"].includes(status) ? "bad" : status === "rolled_back" ? "warn" : "neutral";
  return `<span class="badge ${css}">${escapeHtml(String(status || "unknown").replaceAll("_", " "))}</span>`;
}

function renderRecentJobs() {
  const root = $("recentJobs");
  const jobs = (state.jobs || []).slice(0, 4);
  if (!jobs.length) { root.innerHTML = '<div class="list-item"><div class="main"><strong>No migration jobs yet</strong><small>Start with a paired server and one source container.</small></div></div>'; return; }
  root.innerHTML = jobs.map((job) => `
    <button class="list-item job-open" data-source="${escapeHtml(job.source_server_id)}" data-job="${escapeHtml(job.id)}">
      <div class="main"><strong>${escapeHtml(job.plan?.container_name || "Container")}</strong><small>${escapeHtml(job.phase)} · ${escapeHtml(job.progress_percent)}%</small></div>${statusBadge(job.status)}
    </button>`).join("");
  bindJobButtons();
}

function renderJobs() {
  const root = $("jobsList");
  const jobs = state.jobs || [];
  if (!jobs.length) { root.innerHTML = '<section class="panel muted">No migrations have been recorded.</section>'; return; }
  root.innerHTML = jobs.map((job) => `
    <article class="job-card">
      <div class="job-main">
        <div class="panel-head"><div><strong>${escapeHtml(job.plan?.container_name || "Container")}</strong><small>${escapeHtml(serverById(job.plan?.source_server_id)?.server_name || "Source")} → ${escapeHtml(serverById(job.plan?.destination_server_id)?.server_name || "Destination")}</small></div>${statusBadge(job.status)}</div>
        <div class="progress-track"><div style="width:${Number(job.progress_percent || 0)}%"></div></div>
        <div class="job-meta"><span>${escapeHtml(job.phase)}</span><span>${escapeHtml(job.progress_percent || 0)}%</span><span>${escapeHtml(job.created_at || "")}</span></div>
      </div>
      <div class="history-actions"><button class="secondary job-open" data-source="${escapeHtml(job.source_server_id)}" data-job="${escapeHtml(job.id)}">Details</button>${["completed","rolled_back"].includes(job.status) ? `<button class="danger job-delete" data-source="${escapeHtml(job.source_server_id)}" data-job="${escapeHtml(job.id)}">Delete</button>` : ""}</div>
    </article>`).join("");
  bindJobButtons();
  qsa(".job-delete").forEach(button => button.onclick = () => deleteHistory("finished", button.dataset.job, button.dataset.source));
}

function bindJobButtons() {
  qsa(".job-open").forEach((button) => button.onclick = () => openJob(button.dataset.source, button.dataset.job));
}

function fillServerSelectors() {
  const connected = state.servers.filter((item) => item.connected);
  const options = connected.map((server) => `<option value="${escapeHtml(server.server_id)}">${escapeHtml(server.server_name)}${server.local ? " (this server)" : ""}</option>`).join("");
  const oldSource = $("sourceServer").value;
  const oldDestination = $("destinationServer").value;
  $("sourceServer").innerHTML = options;
  $("destinationServer").innerHTML = options;
  if (connected.length > 1) {
    $("sourceServer").value = connected.some((item) => item.server_id === oldSource) ? oldSource : connected[0].server_id;
    $("destinationServer").value = connected.some((item) => item.server_id === oldDestination && item.server_id !== $("sourceServer").value) ? oldDestination : connected[1].server_id;
  }
}

function initializeWizard() {
  fillServerSelectors();
  setWizardStep(1);
  state.selectedContainerId = "";
  state.analysis = null;
  state.preflight = null;
  state.plan = null;
  if (state.servers.filter((item) => item.connected).length < 2) flash("Pair and connect both Unraid servers before starting a migration.", "bad");
}

function setWizardStep(step) {
  qsa(".wizard-panel").forEach((panel) => panel.classList.toggle("active", panel.id === `wizard-${step}`));
  qsa(".wizard-step").forEach((button) => button.classList.toggle("active", Number(button.dataset.step) === step));
}

async function loadSourceContainers() {
  const sourceId = $("sourceServer").value;
  const source = serverById(sourceId);
  $("containerSourceLabel").textContent = source ? `${source.server_name} · ${source.lan_ip}` : "";
  $("containerPicker").innerHTML = '<div class="list-item muted">Loading containers…</div>';
  const payload = await api(`/api/containers?server_id=${encodeURIComponent(sourceId)}`);
  state.containers = payload.containers || [];
  renderContainerPicker();
}

function renderContainerPicker() {
  const query = $("containerSearch").value.trim().toLowerCase();
  const items = state.containers.filter((item) => !query || item.name.toLowerCase().includes(query) || item.image.toLowerCase().includes(query));
  const root = $("containerPicker");
  if (!items.length) { root.innerHTML = '<div class="list-item muted">No matching containers.</div>'; return; }
  root.innerHTML = items.map((item) => `
    <label class="container-option ${state.selectedContainerId === item.id ? "selected" : ""}">
      <input type="radio" name="sourceContainer" value="${escapeHtml(item.id)}" ${state.selectedContainerId === item.id ? "checked" : ""}>
      <span class="details"><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.image)}</small></span>
      <span class="badge ${item.state === "running" ? "good" : "neutral"}">${escapeHtml(item.state)}</span>
    </label>`).join("");
  qsa('input[name="sourceContainer"]').forEach((radio) => radio.onchange = () => {
    state.selectedContainerId = radio.value;
    $("containerNext").disabled = false;
    renderContainerPicker();
  });
}

async function analyzeSelectedContainer() {
  const sourceId = $("sourceServer").value;
  $("analysisState").textContent = "Analyzing…";
  $("analysisState").className = "badge neutral";
  setWizardStep(3);
  try {
    state.analysis = await api(`/api/analysis?server_id=${encodeURIComponent(sourceId)}&container_id=${encodeURIComponent(state.selectedContainerId)}`);
    populateMapping();
    $("analysisState").textContent = "Ready";
    $("analysisState").className = "badge good";
  } catch (error) {
    $("analysisState").textContent = "Analysis failed";
    $("analysisState").className = "badge bad";
    flash(error.message, "bad");
  }
}

function populateMapping() {
  const analysis = state.analysis;
  $("selectedContainerTitle").textContent = `${analysis.container.name} · ${analysis.container.image}`;
  updateSourceImageExamples();
  const explicitImageVersion = imageHasExplicitVersion(analysis.container.image);
  setImageMode("transfer");
  $("customImageReference").value = explicitImageVersion ? analysis.container.image : "";
  $("existingImageReference").value = "";
  $("advancedImageOptions").open = false;
  imageCheckResults = {}; imageCheckKey = "";
  loadDestinationImages(true);
  $("destinationName").value = analysis.container.name;
  const mode = analysis.network.mode || "bridge";
  $("networkMode").value = mode;
  $("staticIp").value = ["bridge", "host", "none", "default"].includes(mode) ? "" : (analysis.network.ipv4_address || "");
  updateNetworkInputs();

  const mountRoot = $("mountMappings");
  if (!analysis.mounts.length) mountRoot.innerHTML = '<div class="list-item muted">No persistent mounts were detected.</div>';
  else mountRoot.innerHTML = analysis.mounts.map((mount, index) => {
    const destination = mount.type === "volume" ? (mount.destination_volume || mount.volume_name || "") : (mount.destination_path || mount.source || "");
    return `<div class="mapping-row" data-mount-index="${index}">
      <input class="mount-selected" type="checkbox" ${mount.selected && mount.supported ? "checked" : ""} ${mount.supported ? "" : "disabled"}>
      <div class="source"><strong>${escapeHtml(mount.target)}</strong><small>${escapeHtml(mount.type)} · ${escapeHtml(mount.source)} · ${formatBytes(mount.size_bytes)}</small></div>
      <span class="arrow">→</span>
      <input class="mount-destination" value="${escapeHtml(destination)}" ${mount.supported && !mount.runtime_dependency ? "" : "disabled"}>
      <span class="mapping-policy">${mount.runtime_dependency ? "Optional runtime dependency — no data copy; requires approval" : "Conflicts are resolved during preflight"}</span>
    </div>`;
  }).join("");

  const portRoot = $("portMappings");
  if (!analysis.ports.length) portRoot.innerHTML = '<div class="list-item muted">No published ports.</div>';
  else portRoot.innerHTML = analysis.ports.map((port, index) => {
    const sourceServer = serverById($("sourceServer").value);
    const destinationServer = serverById($("destinationServer").value);
    const sourceHostIp = port.host_ip || "";
    const destinationHostIp = sourceHostIp && sourceHostIp === sourceServer?.lan_ip ? (destinationServer?.lan_ip || "") : sourceHostIp;
    return `<div class="mapping-row" data-port-index="${index}">
      <span></span>
      <div class="source"><strong>${escapeHtml(port.target)}/${escapeHtml(port.protocol)}</strong><small>Source ${escapeHtml(sourceHostIp || "*")}:${escapeHtml(port.source_host_port)}</small></div>
      <span class="arrow">→</span>
      <div class="port-destination-group"><input class="port-host-ip" placeholder="Host IP or blank" value="${escapeHtml(destinationHostIp)}"><input class="port-destination" type="number" min="1" max="65535" value="${escapeHtml(port.destination_host_port)}"></div>
      <span></span>
    </div>`;
  }).join("");
}

function updateNetworkInputs() {
  const mode = $("networkMode").value.trim() || "bridge";
  const standard = ["bridge", "host", "none", "default"].includes(mode);
  $("staticIp").disabled = standard;
  $("createNetwork").disabled = standard;
  if (standard) { $("staticIp").value = ""; $("createNetwork").checked = false; }
}

function collectPlan() {
  if (!state.analysis) throw new Error("Container analysis is not ready.");
  const analysis = state.analysis;
  const previousPlan = state.plan;
  const mounts = qsa("[data-mount-index]").map((row) => {
    const source = analysis.mounts[Number(row.dataset.mountIndex)];
    const destination = row.querySelector(".mount-destination").value.trim();
    const previous = previousPlan?.mounts?.find((item) => item.id === source.id);
    const sameDestination = source.type === "bind"
      ? previous?.destination_path === destination
      : previous?.destination_volume === destination;
    return {
      ...source,
      selected: row.querySelector(".mount-selected").checked,
      runtime_confirmed: !!source.runtime_dependency && row.querySelector(".mount-selected").checked && confirm("Reconnect the destination Docker socket? This grants powerful access to Docker on the destination host."),
      destination_path: source.type === "bind" ? destination : source.destination_path,
      destination_volume: source.type === "volume" ? destination : source.destination_volume,
      existing_policy: sameDestination ? (previous?.existing_policy || "error") : "error",
      destructive_confirmed: sameDestination ? !!previous?.destructive_confirmed : false,
    };
  });
  const ports = qsa("[data-port-index]").map((row) => {
    const source = analysis.ports[Number(row.dataset.portIndex)];
    return { ...source, host_ip: row.querySelector(".port-host-ip").value.trim(), destination_host_port: row.querySelector(".port-destination").value.trim() };
  });
  const destinationName = $("destinationName").value.trim();
  if (!destinationName) throw new Error("Destination container name is required.");
  if (!mounts.some((item) => item.selected) && analysis.mounts.some((item) => item.supported)) {
    if (!confirm("No persistent storage is selected. Continue without copying container data?")) throw new Error("Select at least one storage mapping.");
  }
  const networkMode = $("networkMode").value.trim() || "bridge";
  const sourceServer = serverById($("sourceServer").value);
  const destinationServer = serverById($("destinationServer").value);
  const imageMode = selectedImageMode();
  if (imageCheckKey !== imageContextKey() || !["local","available"].includes(imageCheckResults[imageMode]?.status)) throw new Error("Check images and select a verified available migration method before preflight.");
  const previousSameName = previousPlan?.destination_name === destinationName;
  return {
    source_server_id: $("sourceServer").value,
    destination_server_id: $("destinationServer").value,
    source_lan_ip: sourceServer?.lan_ip || "",
    destination_lan_ip: destinationServer?.lan_ip || "",
    container_id: analysis.container.id,
    container_name: analysis.container.name,
    destination_name: destinationName,
    destination_name_policy: previousSameName ? (previousPlan?.destination_name_policy || "error") : "error",
    destination_name_replace_confirmed: previousSameName ? !!previousPlan?.destination_name_replace_confirmed : false,
    image: analysis.container.image,
    source_image: analysis.container.image,
    source_image_id: analysis.container.image_id || "",
    image_mode: imageMode,
    custom_image: $("customImageReference").value.trim(),
    existing_image: $("existingImageReference").value.trim(),
    mounts,
    ports,
    network: {
      mode: networkMode,
      ipv4_address: ["bridge", "host", "none", "default"].includes(networkMode) ? "" : $("staticIp").value.trim(),
      aliases: analysis.network.aliases || [],
      create_if_missing: $("createNetwork").checked,
      blueprint: analysis.network.network || {},
    },
    devices: (previousPlan?.devices || analysis.devices || []).map((item) => ({ ...item })),
    initial_sync: $("initialSync").checked,
    keep_source_container: $("keepSource").checked,
    restart_source_on_failure: $("restartOnFailure").checked,
    template: analysis.template || {},
    privileged: analysis.privileged,
  };
}

async function runPreflight() {
  try {
    state.plan = collectPlan();
    setWizardStep(4);
    await rerunPreflight();
  } catch (error) { flash(error.message, "bad"); }
}

async function rerunPreflight() {
  $("preflightBadge").textContent = "Checking…";
  $("preflightBadge").className = "badge neutral";
  $("preflightResults").innerHTML = '<div class="check-result">Running destination checks…</div>';
  $("startMigration").disabled = true;
  try {
    state.preflight = await api("/api/preflight", { method: "POST", body: JSON.stringify(state.plan) });
    if (state.preflight.destination_image) state.plan.destination_image = state.preflight.destination_image;
    renderPreflight();
  } catch (error) {
    state.preflight = { ok: false, issues: [{ code: "request_failed", message: error.message, actions: [] }], warnings: [] };
    renderPreflight();
  }
}

function conflictActionButtons(issue, issueIndex) {
  return (issue.actions || []).map((action, actionIndex) =>
    `<button class="conflict-action ${action.danger ? "danger compact-action" : "secondary compact-action"}" data-issue-index="${issueIndex}" data-action-index="${actionIndex}">${escapeHtml(action.label)}</button>`
  ).join("");
}

function renderPreflight() {
  const preflight = state.preflight;
  const results = [];
  if (preflight.ok) results.push('<div class="check-result good"><strong>✓</strong><div><span>All required destination checks passed.</span></div></div>');
  (preflight.issues || []).forEach((item, index) => results.push(`
    <div class="check-result bad conflict-card">
      <strong>×</strong>
      <div class="conflict-content"><span>${escapeHtml(item.message)}</span><div class="conflict-actions">${conflictActionButtons(item, index)}</div></div>
    </div>`));
  (preflight.warnings || []).forEach((item) => results.push(`<div class="check-result warn"><strong>!</strong><div><span>${escapeHtml(item.message)}</span></div></div>`));
  $("preflightResults").innerHTML = results.join("") || '<div class="check-result">No preflight output.</div>';
  qsa(".conflict-action").forEach((button) => button.onclick = () => applyConflictAction(
    preflight.issues[Number(button.dataset.issueIndex)],
    preflight.issues[Number(button.dataset.issueIndex)].actions[Number(button.dataset.actionIndex)]
  ));
  $("preflightBadge").textContent = preflight.ok ? "Ready" : "Conflicts found";
  $("preflightBadge").className = `badge ${preflight.ok ? "good" : "bad"}`;
  $("startMigration").disabled = !preflight.ok;
  const source = serverById(state.plan.source_server_id);
  const destination = serverById(state.plan.destination_server_id);
  $("planSummary").innerHTML = `
    <div><small>Direction</small><strong>${escapeHtml(source?.server_name)} → ${escapeHtml(destination?.server_name)}</strong></div>
    <div><small>Container</small><strong>${escapeHtml(state.plan.container_name)}</strong></div>
    <div><small>Storage selected</small><strong>${state.plan.mounts.filter((item) => item.selected).length} mapping(s)</strong></div>
    <div><small>Estimated transfer</small><strong>${formatBytes(preflight.estimated_transfer_bytes)}</strong></div>
    <div><small>Image method</small><strong>${escapeHtml(imageModeLabels[state.plan.image_mode] || state.plan.image_mode)}</strong><small>${escapeHtml(state.plan.destination_image || state.plan.source_image || "")}</small></div>
    <div><small>Network / IP</small><strong>${escapeHtml(state.plan.network.mode)} ${escapeHtml(state.plan.network.ipv4_address || "automatic")}</strong></div>`;
  $("sourcePolicyText").textContent = state.plan.keep_source_container
    ? "The source container remains stopped with Docker auto-restart disabled. Source data is retained; rollback does not copy new destination writes back."
    : "The source container definition will be removed after validation, but its appdata and transferred files will still be retained.";
}

function mappingFromIssue(issue) {
  const id = issue.context?.mount_id;
  return state.plan.mounts.find((item) => item.id === id) || state.plan.mounts[Number(issue.context?.mount_index)];
}

function typedDestructiveConfirmation(message, expected) {
  const typed = prompt(`${message}\n\nType exactly:\n${expected}`);
  return typed === expected;
}

function syncPlanToForm() {
  if (!state.plan) return;
  $("destinationName").value = state.plan.destination_name || "";
  setImageMode(state.plan.image_mode || "transfer");
  $("customImageReference").value = state.plan.custom_image || "";
  $("existingImageReference").value = state.plan.existing_image || "";
  $("networkMode").value = state.plan.network?.mode || "bridge";
  $("staticIp").value = state.plan.network?.ipv4_address || "";
  $("createNetwork").checked = !!state.plan.network?.create_if_missing;
  updateNetworkInputs();
  qsa("[data-mount-index]").forEach((row) => {
    const source = state.analysis.mounts[Number(row.dataset.mountIndex)];
    const mapping = state.plan.mounts.find((item) => item.id === source.id);
    if (!mapping) return;
    row.querySelector(".mount-selected").checked = !!mapping.selected;
    row.querySelector(".mount-destination").value = mapping.type === "volume" ? (mapping.destination_volume || "") : (mapping.destination_path || "");
    const policy = row.querySelector(".mapping-policy");
    if (policy) policy.textContent = mapping.existing_policy && mapping.existing_policy !== "error" ? `Existing data: ${mapping.existing_policy}` : "Conflicts are resolved during preflight";
  });
  qsa("[data-port-index]").forEach((row) => {
    const port = state.plan.ports[Number(row.dataset.portIndex)];
    if (!port) return;
    row.querySelector(".port-host-ip").value = port.host_ip || "";
    row.querySelector(".port-destination").value = port.destination_host_port || "";
  });
}

async function applyConflictAction(issue, action) {
  const context = issue.context || {};
  const mapping = mappingFromIssue(issue);
  let value;
  switch (action.id) {
    case "path_merge":
      mapping.existing_policy = "merge"; mapping.destructive_confirmed = false; break;
    case "path_replace":
      if (!typedDestructiveConfirmation("This deletes all existing destination contents before copying source data.", context.destination)) return;
      mapping.existing_policy = "replace"; mapping.destructive_confirmed = true; break;
    case "path_change":
      value = prompt("Enter a different destination path:", context.destination || mapping?.destination_path || "");
      if (!value) return;
      mapping.destination_path = value.trim(); mapping.existing_policy = "error"; mapping.destructive_confirmed = false; break;
    case "volume_merge":
      mapping.existing_policy = "merge"; mapping.destructive_confirmed = false; break;
    case "volume_replace":
      if (!typedDestructiveConfirmation("This deletes and recreates the existing Docker volume.", context.volume_name)) return;
      mapping.existing_policy = "replace"; mapping.destructive_confirmed = true; break;
    case "volume_skip":
      mapping.existing_policy = "skip"; mapping.destructive_confirmed = false; break;
    case "volume_rename":
      value = prompt("Enter a different destination volume name:", context.volume_name || mapping?.destination_volume || "");
      if (!value) return;
      mapping.destination_volume = value.trim(); mapping.existing_policy = "error"; mapping.destructive_confirmed = false; break;
    case "mount_skip":
      mapping.selected = false; break;
    case "name_change":
      value = prompt("Enter a different destination container name:", state.plan.destination_name || "");
      if (!value) return;
      state.plan.destination_name = value.trim(); state.plan.destination_name_policy = "error"; state.plan.destination_name_replace_confirmed = false; break;
    case "name_replace":
      if (!typedDestructiveConfirmation("This stops and removes the existing destination container definition before creating the migrated container. Its mapped files are not deleted unless separately selected.", context.container_name)) return;
      state.plan.destination_name_policy = "replace"; state.plan.destination_name_replace_confirmed = true; break;
    case "port_auto": {
      const port = state.plan.ports[Number(context.port_index)];
      value = context.suggested_port || prompt("Enter an available destination port:", port?.destination_host_port || "");
      if (!value) return;
      port.destination_host_port = String(value); break;
    }
    case "port_change": {
      const port = state.plan.ports[Number(context.port_index)];
      value = prompt("Enter a different destination port:", port?.destination_host_port || context.host_port || "");
      if (!value) return;
      port.destination_host_port = String(value).trim(); break;
    }
    case "port_host_ip_change": {
      const port = state.plan.ports[Number(context.port_index)];
      value = prompt("Enter the destination host IPv4 address, or leave blank for all interfaces:", port?.host_ip || "");
      if (value === null) return;
      port.host_ip = value.trim(); break;
    }
    case "port_host_ip_clear":
      state.plan.ports[Number(context.port_index)].host_ip = ""; break;
    case "network_create":
      state.plan.network.create_if_missing = true; break;
    case "network_bridge":
      state.plan.network.mode = "bridge"; state.plan.network.ipv4_address = ""; state.plan.network.create_if_missing = false; break;
    case "network_change":
      value = prompt("Enter a destination Docker network name:", state.plan.network.mode || "bridge");
      if (!value) return;
      state.plan.network.mode = value.trim(); state.plan.network.create_if_missing = false; break;
    case "ip_auto":
      state.plan.network.ipv4_address = ""; break;
    case "ip_change":
      value = prompt("Enter another destination static IPv4 address:", state.plan.network.ipv4_address || context.ip || "");
      if (!value) return;
      state.plan.network.ipv4_address = value.trim(); break;
    case "device_skip":
      state.plan.devices[Number(context.device_index)].selected = false; break;
    case "device_change":
      value = prompt("Enter a destination device path:", state.plan.devices[Number(context.device_index)]?.source || context.device || "");
      if (!value) return;
      state.plan.devices[Number(context.device_index)].source = value.trim(); break;
    case "image_transfer":
      state.plan.image_mode = "transfer"; state.plan.custom_image = ""; state.plan.existing_image = ""; break;
    case "image_custom":
      value = prompt("Enter one explicit registry image tag or digest:", state.plan.custom_image || state.plan.source_image || "");
      if (!value) return;
      state.plan.image_mode = "pull_custom"; state.plan.custom_image = value.trim(); break;
    case "image_existing_change":
      value = prompt("Enter or select an image already present on the destination:", state.plan.existing_image || context.image || "");
      if (!value) return;
      state.plan.image_mode = "existing"; state.plan.existing_image = value.trim(); break;
    case "edit_storage":
      syncPlanToForm(); setWizardStep(3); return;
    default:
      flash(`Unsupported conflict action: ${action.id}`, "bad"); return;
  }
  syncPlanToForm();
  await rerunPreflight();
}

async function startMigration() {
  if (!state.preflight?.ok || !state.plan) return;
  const source = serverById(state.plan.source_server_id);
  const destination = serverById(state.plan.destination_server_id);
  const message = `Start migration of ${state.plan.container_name} from ${source?.server_name} to ${destination?.server_name}? The source will be stopped for final synchronization.`;
  if (!confirm(message)) return;
  const button = $("startMigration");
  button.disabled = true;
  button.textContent = "Starting…";
  try {
    const response = await api("/api/migrations", { method: "POST", body: JSON.stringify(state.plan) });
    const ref = { source_server_id: response.source_server_id, job_id: response.job.id };
    saveJobRef(ref);
    flash("Migration job started.");
    await openJob(ref.source_server_id, ref.job_id);
  } catch (error) { flash(error.message, "bad"); }
  finally { button.textContent = "Start migration"; button.disabled = !state.preflight?.ok; }
}

async function openJob(sourceServerId, jobId) {
  state.currentJobRef = { source_server_id: sourceServerId, job_id: jobId };
  if (!$("jobDialog").open) $("jobDialog").showModal();
  clearInterval(state.jobTimer);
  await refreshOpenJob();
  state.jobTimer = setInterval(refreshOpenJob, 2000);
}

async function refreshOpenJob() {
  if (!state.currentJobRef) return;
  try {
    const { source_server_id, job_id } = state.currentJobRef;
    const job = await api(`/api/jobs/${source_server_id}/${job_id}`);
    $("jobDialogTitle").textContent = job.plan?.container_name || "Container migration";
    $("jobStatus").textContent = String(job.status || "").replaceAll("_", " ");
    $("jobPhase").textContent = String(job.phase || "").replaceAll("_", " ");
    $("jobPercent").textContent = `${job.progress_percent || 0}%`;
    $("jobProgressBar").style.width = `${job.progress_percent || 0}%`;
    $("jobError").textContent = job.error || "";
    $("jobLogs").textContent = (job.logs || []).map((item) => `${item.time}  ${item.message}`).join("\n");
    $("jobLogs").scrollTop = $("jobLogs").scrollHeight;
    const rollback = job.status === "completed" && job.plan?.keep_source_container;
    $("rollbackButton").classList.toggle("hidden", !rollback);
    if (["completed", "failed", "rolled_back", "recovery_required"].includes(job.status)) {
      clearInterval(state.jobTimer);
      state.jobTimer = null;
      await loadJobs(false);
    }
  } catch (error) {
    $("jobError").textContent = error.message;
    clearInterval(state.jobTimer);
  }
}

function closeJob() {
  clearInterval(state.jobTimer);
  state.jobTimer = null;
  state.currentJobRef = null;
  $("jobDialog").close();
}

async function loadSettings() {
  try {
    const payload = await api("/api/settings");
    const settings = payload.settings;
    $("serverName").value = settings.server_name || "";
    $("lanIp").value = settings.lan_ip || "";
    $("webPort").value = settings.web_port || 8240;
    $("rsyncPort").value = settings.rsync_port || 8241;
  } catch (error) { flash(error.message, "bad"); }
}

// Event wiring
$("loginForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("loginError").textContent = "";
  try {
    const payload = await api("/api/login", { method: "POST", body: JSON.stringify({ username: $("loginUsername").value, password: $("loginPassword").value }) });
    state.csrf = payload.csrf;
    showApp();
    await loadEverything();
  } catch (error) { $("loginError").textContent = error.message; }
});

$("logoutButton").onclick = async () => {
  try { await api("/api/logout", { method: "POST", body: "{}" }); } catch {}
  state.csrf = "";
  showLogin();
};
qsa(".nav-link").forEach((button) => button.onclick = () => showView(button.dataset.view));
qsa("[data-go]").forEach((button) => button.onclick = () => showView(button.dataset.go));
$("mobileMenu").onclick = () => document.querySelector(".sidebar").classList.toggle("open");
$("refreshServers").onclick = loadServers;
$("refreshJobs").onclick = () => loadJobs();
async function deleteHistory(category, jobId=null, sourceId=null) {
  const localId = localServer()?.server_id;
  const finished = category === "finished";
  const warning = finished ? " Delete completed or rolled-back history permanently? Automatic rollback from deleted completed records will no longer be available. Containers, files and transaction backups will not be removed." : " Delete all failed migration records and their logs? Active and recovery-required jobs will be kept.";
  if (!confirm(warning.trim())) return;
  if (jobId && sourceId !== localId) {
    flash("Open the source server's WebUI to delete this stored migration record.", "bad");
    return;
  }
  const buttons = [$("clearHistoryLogs"), $("deleteFinishedHistory"), ...qsa(".job-delete")];
  buttons.forEach(button=>button.disabled=true);
  try {
    const result = await api("/api/jobs/delete-history", {method:"POST",body:JSON.stringify({category, ...(jobId ? {job_ids:[jobId]} : {})})});
    const deleted = new Set(result.deleted || []);
    localStorage.setItem("unraidMigratorJobRefs", JSON.stringify(jobRefs().filter(ref=>ref.source_server_id!==localId || !deleted.has(ref.job_id))));
    flash("Deleted "+deleted.size+" migration record(s) on this server. Other servers retain their records.");
    await loadJobs();
  } catch(error) { flash(error.message,"bad"); }
  finally { buttons.forEach(button=>button.disabled=false); }
}
$("clearHistoryLogs").onclick = () => deleteHistory("failed");
$("deleteFinishedHistory").onclick = () => deleteHistory("finished");

$("generatePairCode").onclick = async () => {
  try {
    const payload = await api("/api/pair-code", { method: "POST", body: "{}" });
    $("pairCode").textContent = payload.code;
    $("pairExpiry").textContent = `Expires ${new Date(payload.expires * 1000).toLocaleTimeString()}`;
    $("pairCodeBox").classList.remove("hidden");
  } catch (error) { flash(error.message, "bad"); }
};

$("addPeerForm").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("/api/peers", { method: "POST", body: JSON.stringify({ url: $("peerUrl").value, code: $("peerCode").value }) });
    $("addPeerForm").reset();
    flash("Servers paired successfully.");
    await loadServers();
  } catch (error) { flash(error.message, "bad"); }
};

$("settingsForm").onsubmit = async (event) => {
  event.preventDefault();
  try {
    const payload = await api("/api/settings", { method: "POST", body: JSON.stringify({
      server_name: $("serverName").value,
      lan_ip: $("lanIp").value,
      web_port: Number($("webPort").value),
      rsync_port: Number($("rsyncPort").value),
    }) });
    flash(payload.restart_required ? "Settings saved. Recreate the container with matching port values before pairing." : "Settings saved.", payload.restart_required ? "bad" : "good");
    await loadServers();
  } catch (error) { flash(error.message, "bad"); }
};

$("swapServers").onclick = () => {
  const source = $("sourceServer").value;
  $("sourceServer").value = $("destinationServer").value;
  $("destinationServer").value = source;
};
$("directionNext").onclick = async () => {
  if (!$("sourceServer").value || !$("destinationServer").value || $("sourceServer").value === $("destinationServer").value) {
    flash("Choose two different connected servers.", "bad"); return;
  }
  setWizardStep(2);
  try { await loadSourceContainers(); } catch (error) { flash(error.message, "bad"); }
};
$("containerSearch").oninput = renderContainerPicker;
$("containerNext").onclick = analyzeSelectedContainer;
qsa('input[name="imageMode"]').forEach((radio) => radio.addEventListener("change", updateImageModeUI));
$("networkMode").addEventListener("input", updateNetworkInputs);
$("mappingNext").onclick = runPreflight;
$("startMigration").onclick = startMigration;
qsa("[data-back]").forEach((button) => button.onclick = () => {
  const step = Number(button.dataset.back);
  if (step === 3 && state.plan) syncPlanToForm();
  setWizardStep(step);
});
qsa(".wizard-step").forEach((button) => button.onclick = () => {
  const step = Number(button.dataset.step);
  if (step === 1 || (step === 2 && state.containers.length) || (step === 3 && state.analysis) || (step === 4 && state.preflight)) setWizardStep(step);
});

$("closeJobDialog").onclick = closeJob;
$("closeJobDialog2").onclick = closeJob;
$("rollbackButton").onclick = async () => {
  if (!state.currentJobRef || !confirm("Stop the destination container and restart the original source container?")) return;
  try {
    const ref = state.currentJobRef;
    await api(`/api/jobs/${ref.source_server_id}/${ref.job_id}/rollback`, { method: "POST", body: "{}" });
    flash("Rollback completed.");
    await refreshOpenJob();
  } catch (error) { flash(error.message, "bad"); }
};

initialize();

$("checkRegistryImages").onclick = () => checkRegistryImages(false);
$("customImageReference").addEventListener("change", () => checkRegistryImages(false));
$("existingImageReference").addEventListener("change", () => checkRegistryImages(false));

async function loadBackupContainers(){
  try{
    $("backupDestination").innerHTML=state.servers.map(x=>'<option value="'+escapeHtml(x.server_id)+'">'+escapeHtml(x.server_name+(x.local?" (local)":""))+'</option>').join("");
    $("backupDestination").value=localServer()?.server_id||"";
    $("backupRemoteRow").hidden=true;
    const result=await api("/api/containers");
    $("backupContainers").innerHTML=(result.containers||[]).map(c=>'<label class="check-row"><input type="checkbox" class="backup-select" value="'+escapeHtml(c.id)+'"><span><strong>'+escapeHtml(c.name)+'</strong><small>'+escapeHtml(c.image)+' · '+escapeHtml(c.state)+'</small></span></label>').join("");
  }catch(e){flash(e.message,"bad");}
}
let backupPollTimer=null, backupPollBusy=false, trackedBackupId=null, backupSeenActive=new Set();
const backupTerminal=j=>["completed","completed_with_errors","failed","rolled_back","recovery_required"].includes(j.status);
function renderConfigurationReports(job){
  return (job.configuration_reports||[]).map(r=>'<section class="configuration-report"><strong>Configuration verification · '+escapeHtml(r.container)+'</strong><div>'+Object.entries(r.checks||{}).map(([k,v])=>'<div class="configuration-check '+(v==="matched"?"configuration-match":"configuration-mismatch")+'">'+escapeHtml(k)+' — '+escapeHtml(v)+'</div>').join("")+'</div><small>Runtime health: '+escapeHtml(r.runtime_health==="not_tested"?"Not tested at creation":r.runtime_health||"Unknown")+'</small></section>').join("");
}
function backupResultSummary(job){
  // Only published versions are successes. Older logs may not record
  // per-member failures; do not invent an archive error from a restart error.
  const success=new Map();
  for(const v of job.versions||[])if(v.container_name)success.set(v.container_name,v);
  const failed=new Map();
  for(const f of job.member_failures||[]){
    if(!f.container_name||success.has(f.container_name))continue;
    if(!failed.has(f.container_name))failed.set(f.container_name,[]);
    failed.get(f.container_name).push((f.phase||"backup")+": "+(f.error||"No error detail recorded"));
  }
  if(backupTerminal(job)){
    for(const name of job.container_names||[]){
      if(!success.has(name)&&!failed.has(name))failed.set(name,["No published verified backup recorded; inspect operation log and any partial files."]);
    }
  }
  return {success:[...success.values()],failed:[...failed].map(([name,errors])=>({name,errors}))};
}
function renderRestoreOutcome(job){
  if(!backupTerminal(job))return "";
  const names=job.container_names||[job.container_name].filter(Boolean);
  const ok=job.status==="completed";
  const rows=names.map(name=>'<li><strong>'+escapeHtml(name)+'</strong><small>'+escapeHtml(ok?"Restore operation completed":job.status==="rolled_back"?"Group rolled back; not restored":job.status==="recovery_required"?"Recovery required; outcome not confirmed":job.error||"Restore not completed")+'</small></li>').join("");
  return '<section class="backup-result-summary"><h3>Restore results</h3><div class="backup-result-grid"><section class="backup-result-success"><h4>✓ Successful restores ('+(ok?names.length:0)+')</h4>'+(ok?'<ul>'+rows+'</ul>':'<p>No committed restores.</p>')+'</section><section class="backup-result-failed"><h4>✕ Failed / not completed ('+(ok?0:names.length)+')</h4>'+(!ok?'<ul>'+rows+'</ul>':'<p>No failed restores.</p>')+'</section></div><p class="muted">Restore failure does not invalidate or delete the source backup. Rollback and recovery files are retained as required.</p></section>';
}
function renderBackupResultSummary(job){
  if(job.type==="restore")return renderRestoreOutcome(job);
  if(!job.container_names?.length&&!job.member_failures?.length&&!job.versions?.length)return "";
  const {success,failed}=backupResultSummary(job);
  const active=!backupTerminal(job);
  const size=bytes=>Number.isFinite(bytes)&&bytes>=0?formatBytes(bytes):"";
  const good=success.map(v=>'<li><strong>'+escapeHtml(v.container_name)+'</strong><small>Verified and published'+(size(v.bytes)?" · "+escapeHtml(size(v.bytes)):"")+'</small></li>').join("");
  const bad=failed.map(f=>'<li><strong>'+escapeHtml(f.name)+'</strong>'+f.errors.map(e=>'<small>'+escapeHtml(e)+'</small>').join("")+'</li>').join("");
  const remote=job.remote_status&&job.remote_status!=="completed"?'<p class="backup-result-warning">Remote copy: '+escapeHtml(job.remote_status)+(job.remote_error?" — "+escapeHtml(job.remote_error):"")+'. Local verified backups are counted separately.</p>':"";
  const recoveryMessages=[...(job.recovery_errors||[]),...(job.recovery_warnings||[])];
  const recovery=recoveryMessages.length?'<div class="backup-result-warning"><strong>Runtime recovery warnings (not archive failures)</strong><ul>'+recoveryMessages.map(e=>'<li>'+escapeHtml(e)+'</li>').join("")+'</ul></div>':"";
  return '<section class="backup-result-summary" aria-label="Backup results"><h3>Backup results'+(active?" (in progress)":"")+'</h3><div class="backup-result-grid"><section class="backup-result-success"><h4>✓ Successful backups ('+success.length+')</h4>'+(good?'<ul>'+good+'</ul>':'<p>No verified backups published'+(active?" yet":"")+'.</p>')+'</section><section class="backup-result-failed"><h4>✕ Failed / not published ('+failed.length+')</h4>'+(bad?'<ul>'+bad+'</ul>':'<p>No failed backups recorded'+(active?" yet":"")+'.</p>')+'</section></div>'+recovery+remote+'</section>';
}
function renderBackupOperations(jobs){
  const root=$("backupHistory");
  const oldCards=new Map([...root.querySelectorAll("details[data-job]")].map(d=>[d.dataset.job,d.closest("article")]));
  const fingerprint=JSON.stringify(jobs);
  if(root.dataset.renderedJobs===fingerprint)return;
  root.dataset.renderedJobs=fingerprint;
  const incoming=document.createElement("div");
  incoming.innerHTML=jobs.map(j=>{
    const active=!backupTerminal(j), warning=j.status==="completed_with_errors"||j.status==="recovery_required"||(j.remote_status&&j.remote_status!=="completed"&&!active);
    const status=j.status==="completed_with_errors"&&!(j.member_failures||[]).length&&!(j.recovery_errors||[]).length&&(j.recovery_warnings||[]).length?"Completed with warnings":j.status==="completed"&&warning?"Local completed / remote "+j.remote_status:j.status;
    const units=Number.isFinite(j.units_done)&&Number.isFinite(j.units_total)&&j.units_total>0;
    const title=(j.type==="restore"?"Restore":"Backup")+" · "+(j.container_name||(j.container_names||[]).join(", ")||"")+(j.type==="restore"&&j.destination_server_name?" → "+j.destination_server_name:"");
    const progress=active?(units?'<progress max="'+j.units_total+'" value="'+Math.max(0,Math.min(j.units_total,j.units_done))+'"></progress><small>'+escapeHtml(j.phase==="remote_transfer"?"Estimated transfer: "+j.units_done+"%":j.units_done+" / "+j.units_total+" items in phase")+'</small>':'<progress></progress><small>Working…</small>'):"";
    return '<article class="job-card backup-operation '+(active?"operation-active":warning?"operation-warn":j.status==="completed"?"operation-good":"operation-failed")+'"><div class="job-main"><strong>'+escapeHtml(title)+'</strong><p><strong>'+escapeHtml(status)+'</strong> · '+escapeHtml(j.phase)+'</p><small>'+escapeHtml(new Date(j.created_at).toLocaleString())+'</small><p>'+escapeHtml(j.detail||"")+'</p>'+progress+(active&&(j.recovery_pending||[]).length?'<ul>'+j.recovery_pending.map(p=>'<li>'+escapeHtml(p)+'</li>').join('')+'</ul>':'')+'<small>'+escapeHtml([j.backup_origin_server_name?"Backup origin: "+j.backup_origin_server_name:"",j.destination_server_name?"Restore destination: "+j.destination_server_name:"",j.restored_networks?"Restored networks: "+Object.keys(j.restored_networks).join(", "):"",j.created_network_name?"Network creation attempted: "+j.created_network_name+(j.created_network_id?" (created; retained)":" (check Docker inventory)"):"",j.archive_path,j.partial_path?"Unpublished partial files: "+j.partial_path:"",j.versions?"Verified archives: "+Math.max(j.versions.length,Number(j.verified_archive_count||0))+" · Published: "+j.versions.length:"",...(j.member_failures||[]).map(f=>f.container_name+" ("+f.phase+"): "+f.error),j.error,j.remote_status?"Remote: "+j.remote_status:"",j.remote_error,j.remote_retry&&j.remote_status!=="completed"?(j.remote_retry_exhausted||Number(j.remote_retry_count||0)>=24?"Automatic retries stopped (24/24); local copies protected":"Remote retries "+Number(j.remote_retry_count||0)+"/24; "+(j.remote_next_attempt?"next attempt after "+new Date(j.remote_next_attempt*1000).toLocaleString():"attempt in progress")+"; local copies protected"):"",j.recovery_note,j.template_note,j.configuration_note,j.retention_result,...(j.preserved_paths||[]).map(p=>"Preserved original: "+p),...(j.deleted_original_paths||[]).map(p=>"Deleted original contents: "+p),...(j.cleanup_errors||[]),...(j.recovery_errors||[])].filter(Boolean).join(" · "))+'</small>'+renderConfigurationReports(j)+'<details data-job="'+escapeHtml(j.id)+'" '+(active?"open":"")+'><summary>Operation log</summary><div class="backup-log-controls"><label><input type="checkbox" data-follow-log checked> Follow new messages</label> <button type="button" class="secondary" data-copy-log>Copy log</button></div><pre class="job-logs" tabindex="0">'+escapeHtml((j.events||[]).map(e=>new Date(e.at).toLocaleTimeString()+" · "+e.phase+" · "+e.detail).join("\n")||"No detailed events recorded.")+'</pre></details>'+renderBackupResultSummary(j)+'</div></article>';
  }).join("")||'<p class="muted">No operation logs.</p>';
  const desired=[];
  for(const card of [...incoming.children]){
    const d=card.querySelector("details[data-job]");
    if(!d){desired.push(card);continue;}
    const existing=oldCards.get(d.dataset.job);
    if(existing){
      // Keep the existing details and pre elements mounted while updating
      // their siblings. Never detach the log during the two-second poll.
      const old=existing.querySelector("details[data-job]");
      const pre=old.querySelector("pre"),next=d.querySelector("pre");
      const top=pre.scrollTop,left=pre.scrollLeft;
      const follow=old.open&&old.querySelector("[data-follow-log]").checked&&pre.scrollHeight-pre.clientHeight-top<24;
      existing.className=card.className;
      const main=existing.querySelector(".job-main"),fresh=card.querySelector(".job-main");
      // Update header and result footer independently; leave the log mounted.
      const before=[...main.children].filter(el=>el!==old&&!el.classList.contains("backup-result-summary"));
      const after=[...fresh.children].filter(el=>el!==d&&!el.classList.contains("backup-result-summary"));
      if(before.map(el=>el.outerHTML).join("")!==after.map(el=>el.outerHTML).join("")){
        before.forEach(el=>el.remove());
        after.forEach(el=>main.insertBefore(el,old));
      }
      const previousSummary=main.querySelector(".backup-result-summary"), nextSummary=fresh.querySelector(".backup-result-summary");
      if(previousSummary&&nextSummary){
        if(previousSummary.outerHTML!==nextSummary.outerHTML)previousSummary.replaceWith(nextSummary);
      }else if(nextSummary)main.append(nextSummary);
      else if(previousSummary)previousSummary.remove();
      if(pre.textContent!==next.textContent){
        pre.textContent=next.textContent;
        pre.scrollTop=follow?pre.scrollHeight:top;
        pre.scrollLeft=left;
      }
      desired.push(existing);
    }else{
      const pre=d.querySelector("pre");
      d.querySelector("[data-follow-log]").onchange=e=>{if(e.target.checked)pre.scrollTop=pre.scrollHeight;};
      d.querySelector("[data-copy-log]").onclick=()=>{
        const select=()=>{const range=document.createRange();range.selectNodeContents(pre);const selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);flash("Log selected. Press Ctrl+C to copy.");};
        if(navigator.clipboard?.writeText)navigator.clipboard.writeText(pre.textContent).then(()=>flash("Log copied.")).catch(select);else select();
      };
      desired.push(card);
    }
  }
  // Remove obsolete cards, then insert only when order actually changes.
  for(const child of [...root.children])if(!desired.includes(child))child.remove();
  desired.forEach((card,index)=>{
    if(root.children[index]!==card)root.insertBefore(card,root.children[index]||null);
  });
}
async function pollBackupOperations(){
  if(backupPollBusy||state.currentView!=="backup-history")return;
  backupPollBusy=true;
  try{
    const result=await api("/api/backups"),jobs=result.jobs||[];
    renderBackupOperations(jobs);
    const active=jobs.filter(j=>!backupTerminal(j));
    const finished=jobs.filter(j=>backupTerminal(j)&&backupSeenActive.has(j.id));
    active.forEach(j=>backupSeenActive.add(j.id));
    if(finished.length){
      finished.forEach(j=>backupSeenActive.delete(j.id));
      await loadBackupCatalog();
    }
    const tracked=jobs.find(j=>j.id===trackedBackupId);
    $("backupLiveNotice").textContent=tracked?((tracked.type==="restore"?"Restore":"Backup")+" · "+tracked.status+" · "+tracked.phase+(tracked.error?" · "+tracked.error:"")+(tracked.remote_status?" · Remote: "+tracked.remote_status:"")):active.length?"Operation running — refreshing automatically.":"";
    $("clearBackupOperations").disabled=active.length>0||jobs.some(j=>j.status==="recovery_required");
  }catch(e){$("backupLiveNotice").textContent="Live status temporarily unavailable: "+e.message+" — retrying.";}
  finally{backupPollBusy=false;}
}
async function loadBackupHistory(){
  await loadBackupCatalog();
  await pollBackupOperations();
  if(!backupPollTimer)backupPollTimer=setInterval(pollBackupOperations,2000);
}
$("clearBackupOperations").onclick=async()=>{
  if(!confirm("Clear completed and failed backup/restore operation logs? Backup archives and internal recovery records are preserved."))return;
  try{
    const result=await api("/api/backups/clear-operations",{method:"POST",body:"{}"});
    trackedBackupId=null;
    flash("Cleared "+result.cleared+" operation records from history.");
    await pollBackupOperations();
  }catch(e){flash(e.message,"bad");}
};
$("purgeLocalBackups").onclick=async()=>{
  const phrase="PURGE /mnt/user/backups/docker";
  if(!confirm("PERMANENT DELETION on the current server only.\n\nAll contents of /mnt/user/backups/docker will be deleted, including verified, pinned, protected, incomplete backups and pending remote copies stored locally. Backup/restore operation logs will be cleared. Remote servers, schedules and container appdata are not deleted. Internal runtime recovery journals are preserved.\n\nThis cannot be undone. Continue?"))return;
  const confirmation=prompt("Type exactly: "+phrase);
  if(confirmation!==phrase)return;
  const button=$("purgeLocalBackups");
  button.disabled=true;
  try{
    const result=await api("/api/backups/purge",{method:"POST",body:JSON.stringify({confirmation})});
    trackedBackupId=null;
    flash("Purge complete: "+result.removed_entries+" storage entries removed; "+result.cleared_logs+" operation logs cleared.");
    await loadBackupHistory();
  }catch(e){flash("Purge did not complete; check storage and retry: "+e.message,"bad");}
  finally{button.disabled=false;}
};
$("backupRefresh").onclick=loadBackupHistory;
$("backupStart").onclick=async()=>{
  const ids=qsa(".backup-select:checked").map(x=>x.value);
  if(!ids.length){flash("Select containers first","bad");return;}
  try{
    const plan=await api("/api/backups/plan",{method:"POST",body:JSON.stringify({container_ids:ids,path:$("backupPath").value})});
    if(!confirm("Create verified backup?\nStop order: "+plan.stop_order.join(" → ")+"\nRecovery order: "+plan.start_order.join(" → ")+"\nOnly containers originally running will be restarted."))return;
    const destination=$("backupDestination").value;
    const remote=destination!==localServer()?.server_id;
    if(remote&&!confirm("Remote backup uses unencrypted LAN transfer. A verified local copy is retained. Continue on this trusted network?"))return;
    const job=await api("/api/backups/start",{method:"POST",body:JSON.stringify({container_ids:ids,path:$("backupPath").value,exact_images:$("backupImages").checked,destination_server_id:destination,remote_path:$("backupRemotePath").value,remote_confirmed:remote})});
    trackedBackupId=job.id;
    backupSeenActive.add(job.id);
    $("backupCatalogRoot").value=$("backupPath").value;
    showView("backup-history");
  }catch(e){flash(e.message,"bad");}
};

let catalogVersions=[], catalogFailedVersions=[];
let catalogStorageServer=null;
let catalogVerified=new Map();
async function loadBackupCatalog(){
  try{
    const result=await api("/api/backups/catalog?root="+encodeURIComponent($("backupCatalogRoot").value.trim()));
    catalogStorageServer=result.storage_server||null;
    catalogVersions=result.versions||[];
    catalogFailedVersions=result.failed_versions||[];
    renderBackupDestination();
    renderBackupCatalog();
  }catch(e){catalogStorageServer=null;catalogVersions=[];catalogFailedVersions=[];renderBackupDestination();$("backupCatalog").textContent=e.message;}
}
function renderBackupDestination(){
  const server=catalogStorageServer;
  $("backupCurrentServer").textContent=server?server.server_name+" (current server)"+(server.lan_ip?" · "+server.lan_ip:""):"Destination not verified";
  const peers=state.servers.filter(s=>!s.local&&s.connected);
  const root=$("backupPeerLinks");root.replaceChildren();
  for(const peer of peers){
    if(!/^\d{1,3}(\.\d{1,3}){3}$/.test(peer.lan_ip||"")||!Number.isInteger(Number(peer.web_port))||Number(peer.web_port)<1||Number(peer.web_port)>65535)continue;
    const a=document.createElement("a");a.href="http://"+peer.lan_ip+":"+peer.web_port+"/";a.target="_blank";a.rel="noopener noreferrer";a.textContent="Open "+peer.server_name+" WebUI";root.append(a);
  }
}
function confirmRestoreDestination(plan,v,method){
  const target=plan.destination;
  if(!target?.server_id||target.server_id!==catalogStorageServer?.server_id){
    throw Error("Restore destination could not be verified. Refresh Backup history.");
  }
  const origin=plan.origin_server_name||v.server_name;
  return confirm("RESTORE DESTINATION\n\nBackup origin: "+origin+"\nBackup accessed on: "+catalogStorageServer.server_name+"\nRestore to: "+target.server_name+(target.lan_ip?" ("+target.lan_ip+")":"")+" — CURRENT SERVER\nMethod: "+method+"\nBackup: "+new Date(v.created_at).toLocaleString()+"\n\nOnly the current server will be modified. To restore on a paired server, cancel and open its WebUI, then discover the backup there. Continue?");
}
function renderBackupCatalog(){
  const expanded=new Set([...$("backupCatalog").querySelectorAll("details[data-catalog-group][open]")].map(d=>d.dataset.catalogGroup));
  const q=$("backupSearch").value.toLowerCase(), groups=new Map();
  for(const v of catalogVersions){
    if(![v.container_name,v.server_name,v.image].join(" ").toLowerCase().includes(q))continue;
    const key=JSON.stringify([v.server_id,v.container_name]);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(v);
  }
  $("backupCatalogCount").textContent=groups.size+" containers · "+[...groups.values()].reduce((n,items)=>n+items.length,0)+" backup versions";
  $("backupCatalog").innerHTML=(groups.size?'<div class="backup-catalog-heading" aria-hidden="true"><span>Container</span><span>Origin</span><span>Versions</span><span>Latest backup</span></div>':"")+[...groups.entries()].map(([key,items])=>'<details class="backup-group" data-catalog-group="'+escapeHtml(key)+'" '+(expanded.has(key)?"open":"")+'> <summary><strong>'+escapeHtml(items[0].container_name)+'</strong><span>'+escapeHtml(items[0].server_name)+'</span><span>'+items.length+'</span><span>'+escapeHtml(new Date(Math.max(...items.map(v=>new Date(v.created_at).getTime()))).toLocaleString())+'</span></summary><div class="backup-group-versions">'+items.map((v,i)=>'<div class="backup-version"><div><strong>'+escapeHtml(new Date(v.created_at).toLocaleString())+'</strong><small>'+escapeHtml(v.image||"")+' · '+formatBytes(v.bytes)+' · '+escapeHtml((catalogVerified.get(v.id)||"Not reverified")+(v.pinned?" · Protected":""))+'</small><small>'+escapeHtml(v.path)+'</small><small class="restore-route">Origin: '+escapeHtml(v.server_name)+' → Restore to: '+escapeHtml(catalogStorageServer?.server_name||'Unknown')+' (current)</small></div><div class="history-actions"><button class="primary backup-restore" data-id="'+escapeHtml(v.id)+'">Restore</button><button class="secondary backup-verify" data-id="'+escapeHtml(v.id)+'">Verify</button><button class="secondary backup-pin" data-id="' + escapeHtml(v.id) + '">'+(v.pinned?'Unpin':'Keep permanently')+'</button><button class="danger backup-delete" data-id="'+escapeHtml(v.id)+'">Delete</button></div></div>').join("")+'</div></details>').join("")||'<p class="muted">No matching backup versions found.</p>';
  const failed=catalogFailedVersions.filter(v=>[v.container_name,v.server_name,v.error].join(" ").toLowerCase().includes(q));
  const section=document.createElement("details");
  section.className="failed-backup-catalog";
  section.innerHTML='<summary><strong>Failed backups ('+failed.length+')</strong></summary><p class="muted">Incomplete or unpublished captures. Not eligible for restoration. Verified unpublished data and active recovery records are protected.</p>'+ (failed.length?failed.map(v=>'<div class="backup-version"><div><strong>✕ '+escapeHtml(v.container_name)+'</strong><small>'+escapeHtml(v.server_name)+' · '+escapeHtml(new Date(v.created_at).toLocaleString())+' · '+escapeHtml(v.phase||"failed")+'</small><small>'+escapeHtml(v.error||"")+'</small><small>'+escapeHtml(v.path)+'</small><small>'+escapeHtml(v.protected_verified_data?"Verified unpublished data — protected":v.has_partial_data?"Incomplete files retained":"Failure record only")+'</small></div><button class="danger failed-backup-delete" data-id="'+escapeHtml(v.id)+'" '+(v.protected_verified_data?"disabled":"")+'>Delete failed backup</button></div>').join(""):'<p class="muted">No matching failed backups.</p>');
  $("backupCatalog").append(section);
  section.querySelectorAll(".failed-backup-delete").forEach(b=>b.onclick=async()=>{
    const v=catalogFailedVersions.find(x=>x.id===b.dataset.id);
    if(!v||!confirm("Delete only this failed backup and its incomplete files? Successful backups and recovery records are not deleted."))return;
    try{
      await api("/api/backups/failed/delete",{method:"POST",body:JSON.stringify({root:$("backupCatalogRoot").value.trim(),id:v.id,path:v.path,confirmed:true})});
      flash("Failed backup deleted.");await loadBackupCatalog();
    }catch(e){flash(e.message,"bad");}
  });
  qsa(".backup-group-restore").forEach(b=>b.onclick=()=>restoreBackupGroup(b.dataset.id));
  qsa(".backup-alternate").forEach(b=>b.onclick=()=>restoreBackupVersion(b.dataset.id,true));
  qsa(".backup-permanent-replace").forEach(b=>b.onclick=()=>restoreBackupVersion(b.dataset.id,false,true,true));
  qsa(".backup-replace").forEach(b=>b.onclick=()=>restoreBackupVersion(b.dataset.id,false,true));
  qsa(".backup-restore").forEach(b=>b.onclick=()=>openRestoreOptions(b.dataset.id));
  qsa(".backup-pin").forEach(b=>b.onclick=()=>{const v=catalogVersions.find(x=>x.id===b.dataset.id);if(v)backupCatalogAction(v.id,v.pinned?"unpin":"pin");});
  qsa(".backup-verify").forEach(b=>b.onclick=()=>backupCatalogAction(b.dataset.id,"verify"));
  qsa(".backup-delete").forEach(b=>b.onclick=()=>backupCatalogAction(b.dataset.id,"delete"));
}
async function backupCatalogAction(id,action){
  const version=catalogVersions.find(v=>v.id===id);
  if(!version)return;
  if(action==="delete"&&!confirm("Permanently delete this backup version and its archives?"))return;
  try{
    const result=await api("/api/backups/catalog/action",{method:"POST",body:JSON.stringify({root:$("backupCatalogRoot").value.trim(),id,path:version.path,action,confirmed:action==="delete"})});
    if(action==="verify")catalogVerified.set(id,"Verified");
    else catalogVerified.delete(id);
    flash(action==="verify"?"Backup checksum verification passed":action==="delete"?"Backup version deleted":action==="pin"?"Backup protected":"Backup unpinned");
    await loadBackupCatalog();
  }catch(e){if(action==="verify"){catalogVerified.set(id,"Verification failed");renderBackupCatalog();}flash(e.message,"bad");}
}
$("backupExpandAll").onclick=()=> $("backupCatalog").querySelectorAll("details").forEach(d=>d.open=true);
$("backupCollapseAll").onclick=()=> $("backupCatalog").querySelectorAll("details").forEach(d=>d.open=false);
$("backupDiscover").onclick=loadBackupCatalog;
$("backupSearch").oninput=renderBackupCatalog;

async function restoreBackupVersion(id,alternate=false,replace=false,permanent=false,networkChoice={}){
  const v=catalogVersions.find(x=>x.id===id);
  if(!v)return;
  const payload={root:$("backupCatalogRoot").value.trim(),id:v.id,path:v.path};
  Object.assign(payload,networkChoice);
  if(replace)payload.replace_container=true;
  if(permanent)payload.permanent_replace=true;
  if(alternate){const name=prompt("New container name",v.container_name+"-recovered");if(!name)return;payload.alternate_name=name.trim();}
  try{
    let plan=await api("/api/restores/plan",{method:"POST",body:JSON.stringify(payload)});
    if(plan.alternate||plan.network_selected){
      const options=await configureAlternateRestore(plan);
      if(!options)return;
      if(!plan.alternate)delete options.alternate_storage;
      Object.assign(payload,options);
      plan=await api("/api/restores/plan",{method:"POST",body:JSON.stringify(payload)});
      if(!confirm("Create stopped container "+plan.container+"? Network: "+(plan.network_name||"archived")+" · IPv4: "+(plan.static_ipv4||"automatic")+" . New storage: "+plan.paths.join(", ")+" . Published ports: "+(Object.entries(payload.alternate_ports).map(([k,v])=>v+" → "+k).join(", ")||"none")+". Existing data remains untouched."))return;
    }
    while(true){
      const review=await reviewRestoreComparison(plan,true);
      if(!review)return;
      if(review===true)break;
      payload.configuration_edits={...(payload.configuration_edits||{}),...review};
      plan=await api("/api/restores/plan",{method:"POST",body:JSON.stringify(payload)});
    }
    payload.comparison_digest=plan.comparison_digest;
    if(!confirmRestoreDestination(plan,v,permanent?"Delete and replace":replace?"Replace container":alternate?"Restore as new":"Restore"))return;
    payload.destination_server_id=plan.destination.server_id;
    if(plan.replace_id){
      const phrase=prompt("Replace "+plan.container+" with archived configuration? The existing container will be stopped and renamed, its data preserved separately, and the replacement left stopped. The old container must never be started against the restored paths. Type REPLACE CONTAINER to approve.");
      if(phrase!=="REPLACE CONTAINER")return;
      payload.replace_container_id=plan.replace_id;payload.replace_confirmation=phrase;
      if(permanent){
        const extra=prompt("PERMANENT REPLACEMENT: "+plan.container+" and the previous contents of these directories will be permanently removed after the replacement is created stopped: "+(plan.existing_paths||[]).join(", ")+". The replacement will NOT be runtime-health-tested. The selected backup archive is retained, but the previous container writable layer and appdata cannot be recovered through this job. Type DELETE PREVIOUS CONTAINER to confirm.");
        if(extra!=="DELETE PREVIOUS CONTAINER")return;
        payload.permanent_confirmation=extra;
      }
    }
    if(!confirm((plan.recreate?"Recreate missing container ":"Restore existing container ")+plan.container+"? Existing data will be preserved for rollback. Paths: "+plan.paths.join(", ")))return;
    if(plan.existing_container_id&&!confirm("A destination container named "+plan.container+" already exists. Restore data into this existing container? Its current Docker configuration and image will be retained, its current appdata preserved, and it will remain stopped with restart disabled after recovery. Cancel to leave it untouched."))return;
    let storagePolicy="preserve",deleteConfirmation="";
    if(plan.cross_server&&plan.existing_paths?.length&&!plan.existing_container_id&&!plan.replace_id){
      storagePolicy=await chooseRestoreStorage(plan.existing_paths);
      if(!storagePolicy)return;
      if(storagePolicy==="delete"){
        const phrase=prompt("PERMANENT DATA DELETION\n\n"+plan.existing_paths.join("\n")+"\n\nThe original directories will be temporarily retained until the backup is restored and the stopped container is recreated. Then their previous contents will be permanently deleted. The restored container is not health-tested because cross-server recovery leaves it stopped. You cannot recover the previous contents through this restore job after deletion. The selected backup archive is retained.\n\nType DELETE ORIGINAL DATA to confirm:");
        if(phrase!=="DELETE ORIGINAL DATA")return;
        deleteConfirmation=phrase;
      }
    }
    if(plan.cross_server&&!confirm("Recover this backup on this server? The recovered container will remain STOPPED with Docker restart disabled. Disable Unraid autostart and confirm the original is offline before manually starting."))return;
    if(plan.recreate&&plan.socket&&!confirm("Reconnect the archived Docker socket mount? This grants host-level Docker control."))return;
    if(plan.recreate&&plan.modules&&!confirm("Reconnect the host kernel modules at /lib/modules as read-only? The modules are not restored from backup."))return;
    const job=await api("/api/restores/start",{method:"POST",body:JSON.stringify({...payload,confirmed:true,socket_confirmed:!!plan.socket,modules_confirmed:!!plan.modules,cross_server_confirmed:!!plan.cross_server,preserve_existing_paths:(plan.cross_server||plan.replace_id)?(plan.existing_paths||[]).slice().sort():[],existing_storage_policy:storagePolicy,delete_confirmation:deleteConfirmation,existing_container_id:plan.existing_container_id||"",existing_container_confirmed:!!plan.existing_container_id,alternate_confirmed:!!plan.alternate})});
    trackedBackupId=job.id;
    backupSeenActive.add(job.id);
    flash("Restore started. Live status is displayed below.");
    await loadBackupHistory();
  }catch(e){flash(e.message,"bad");}
}

async function loadScheduleView(){
  try{
    const select=$("scheduleDestination"),previous=select.value;
    select.innerHTML=state.servers.map(s=>'<option value="'+escapeHtml(s.server_id)+'">'+escapeHtml(s.server_name+(s.local?" (local)":s.connected?" (remote)":" (remote, offline)"))+'</option>').join("");
    select.value=state.servers.some(s=>s.server_id===previous)?previous:localServer()?.server_id||"";
    $("scheduleRemoteRow").hidden=select.value===localServer()?.server_id;
    const c=await api("/api/containers");
    $("scheduleContainers").innerHTML=(c.containers||[]).map(x=>'<label class="check-row"><input class="schedule-select" type="checkbox" value="'+escapeHtml(x.id)+'"><span>'+escapeHtml(x.name)+'</span></label>').join("");
    await loadSchedules();
  }catch(e){flash(e.message,"bad");}
}
async function loadSchedules(){
  const r=await api("/api/backups/schedules");
  $("scheduleList").innerHTML=(r.schedules||[]).map(p=>'<article class="job-card"><div class="job-main"><strong>'+escapeHtml(p.name)+'</strong><small>'+escapeHtml(p.frequency+' · '+p.time+' UTC · '+(p.enabled?'Enabled':'Disabled'))+'</small><small>'+escapeHtml(p.containers.join(", ")+' · Keep '+p.keep)+'</small><small>'+escapeHtml("Destination: "+(state.servers.find(s=>s.server_id===p.plan?.destination_server_id)?.server_name||p.plan?.destination_server_id||"Local")+" · Local: "+(p.plan?.path||"")+(p.plan?.remote_path?" · Remote: "+p.plan.remote_path:""))+'</small><small>'+escapeHtml(p.last_result||"")+'</small></div><div class="history-actions"><button class="secondary schedule-toggle" data-id="'+escapeHtml(p.id)+'">'+(p.enabled?'Disable':'Enable')+'</button><button class="danger schedule-delete" data-id="'+escapeHtml(p.id)+'">Delete</button></div></article>').join("")||'<p class="muted">No backup schedules.</p>';
  qsa(".schedule-toggle").forEach(b=>b.onclick=()=>scheduleChange("toggle",b.dataset.id));
  qsa(".schedule-delete").forEach(b=>b.onclick=()=>{if(confirm("Delete this schedule? Existing backups will be retained."))scheduleChange("delete",b.dataset.id);});
}
async function scheduleChange(action,id){
  try{await api("/api/backups/schedules",{method:"POST",body:JSON.stringify({action,id})});await loadSchedules();}catch(e){flash(e.message,"bad");}
}
$("scheduleDestination").onchange=()=>{$("scheduleRemoteRow").hidden=$("scheduleDestination").value===localServer()?.server_id; $("scheduleRemoteConfirm").checked=false;};
$("scheduleCreate").onclick=async()=>{
  try{
    await api("/api/backups/schedules",{method:"POST",body:JSON.stringify({action:"create",name:$("scheduleName").value,path:$("schedulePath").value,destination_server_id:$("scheduleDestination").value,remote_path:$("scheduleRemotePath").value,remote_confirmed:$("scheduleRemoteConfirm").checked,frequency:$("scheduleFrequency").value,time:$("scheduleTime").value,weekday:Number($("scheduleWeekday").value),monthday:Number($("scheduleMonthday").value),keep:Number($("scheduleKeep").value),exact_images:$("scheduleImages").checked,container_ids:qsa(".schedule-select:checked").map(x=>x.value)})});
    flash("Schedule created disabled. Enable when ready.");await loadSchedules();
  }catch(e){flash(e.message,"bad");}
};

$("backupDestination").onchange=()=>{$("backupRemoteRow").hidden=$("backupDestination").value===localServer()?.server_id;};

async function restoreBackupGroup(id){
  const v=catalogVersions.find(x=>x.id===id);
  if(!v)return;
  const payload={root:$("backupCatalogRoot").value.trim(),id:v.id,path:v.path};
  try{
    const plan=await api("/api/restores/group-plan",{method:"POST",body:JSON.stringify(payload)});
    if(!await reviewRestoreComparison(plan))return;
    payload.comparison_digest=plan.comparison_digest;
    if(!confirmRestoreDestination(plan,v,"Restore group"))return;
    payload.destination_server_id=plan.destination.server_id;
    if(!confirm("Recreate the complete group, stopped, in this order?\n"+plan.containers.join(" → ")+"\nAll names and storage must be unused. Disable Unraid autostart and fence the original group before starting manually."))return;
    if(plan.runtime_dependencies&&!confirm("Reconnect archived host runtime dependencies, including any Docker socket (host-level control) or read-only kernel modules?"))return;
    const job=await api("/api/restores/group-start",{method:"POST",body:JSON.stringify({...payload,confirmed:true,runtime_confirmed:!!plan.runtime_dependencies})});
    trackedBackupId=job.id;
    backupSeenActive.add(job.id);
    await loadBackupHistory();
  }catch(e){flash(e.message,"bad");}
}

function chooseRestoreStorage(paths){
  return new Promise(resolve=>{
    const dialog=document.createElement("dialog");
    dialog.className="restore-storage-dialog";
    const heading=document.createElement("h3");
    heading.textContent="Existing destination storage detected";
    const list=document.createElement("pre");
    list.textContent=paths.join("\n");
    const text=document.createElement("p");
    text.textContent="Choose what to do with the previous appdata. Neither option merges directories.";
    dialog.append(heading,list,text);
    for(const [value,label,description] of [
      ["preserve","Preserve existing data and restore backup","Recommended: retain the original directories for recovery."],
      ["delete","Delete existing data and restore backup","Permanently remove the original directories after successful recreation. Additional confirmation required."],
      ["","Cancel","Do not restore."]
    ]){
      const button=document.createElement("button");
      button.type="button";
      button.className=value==="delete"?"danger":value==="preserve"?"primary":"secondary";
      button.textContent=label;
      button.onclick=()=>{dialog.close();resolve(value);dialog.remove();};
      const row=document.createElement("div");
      row.append(button);
      const note=document.createElement("p");
      note.textContent=description;
      row.append(note);
      dialog.append(row);
    }
    dialog.addEventListener("cancel",()=>{resolve("");dialog.remove();});
    document.body.append(dialog);
    dialog.showModal();
  });
}

function configureAlternateRestore(plan){
  return new Promise(resolve=>{
    const d=document.createElement("dialog");d.className="restore-storage-dialog";
    const heading=document.createElement("h3");heading.textContent="Configure new container: "+plan.container;d.append(heading);
    const form=document.createElement("form");d.append(form);
    const storage=[],ports=[];
    const add=(label,value,type)=>{
      const row=document.createElement("label");row.textContent=label;
      const input=document.createElement("input");input.type=type;input.value=value;row.append(input);form.append(row);return input;
    };
    for(const [source,target] of Object.entries(plan.storage_map||{})){
      const input=add("Original storage: "+source+" — new destination",target,"text");input.required=true;storage.push([source,input]);
    }
    const note=document.createElement("p");note.textContent="Optional host ports (all IPv4 interfaces). Leave blank to disable publication. Docker reservations are checked; other host services may still occupy a port.";form.append(note);
    for(const key of (plan.network_selected&&plan.network_driver!=="bridge"?[]:plan.port_options||[])){
      const original=plan.comparison?.[0]?.original?.Ports?.[key]||[];
      const input=add("Host port for "+key+" (original: "+(original.map(x=>x.HostPort).join(", ")||"not published")+")","","number");input.min="1";input.max="65535";input.step="1";ports.push([key,input]);
    }
    const submit=document.createElement("button");submit.type="submit";submit.className="primary";submit.textContent="Validate configuration";form.append(submit);
    const cancel=document.createElement("button");cancel.type="button";cancel.className="secondary";cancel.textContent="Cancel";form.append(cancel);
    const finish=value=>{d.close();d.remove();resolve(value);};
    cancel.onclick=()=>finish(null);
    d.addEventListener("cancel",e=>{e.preventDefault();finish(null);});
    form.onsubmit=e=>{e.preventDefault();finish({alternate_storage:Object.fromEntries(storage.map(([k,v])=>[k,v.value.trim()])),alternate_ports:Object.fromEntries(ports.filter(([,v])=>v.value!=="").map(([k,v])=>[k,Number(v.value)]))});};
    document.body.append(d);d.showModal();
  });
}

async function legacyRestoreOptions(id){
  const v=catalogVersions.find(x=>x.id===id);if(!v)return;
  try{
    const o=await api("/api/restores/options",{method:"POST",body:JSON.stringify({root:$("backupCatalogRoot").value.trim(),id:v.id,path:v.path})});
    if(o.destination?.server_id!==catalogStorageServer?.server_id)throw Error("Destination changed; refresh history");
    const d=document.createElement("dialog");d.className="restore-storage-dialog";
    const heading=document.createElement("h3");heading.textContent="Restore "+v.container_name+" · "+v.server_name+" → "+o.destination.server_name;d.append(heading);
    const note=document.createElement("p");note.textContent=(o.existing?"Destination container exists.":"Container name available.")+" Archived network: "+o.source_network;d.append(note);
    const label=document.createElement("label");label.textContent="Destination network for new containers (old IP and aliases are not copied)";
    const select=document.createElement("select");select.style.width="100%";
    const opt=(value,text)=>{const e=document.createElement("option");e.value=value;e.textContent=text;select.append(e);};
    opt("","Keep archived configuration (standard networks only)");
    for(const n of o.networks||[])opt(n.id,n.name+" ("+n.driver+")");
    opt("__create_bridge__","Create a new private bridge network");
    if(o.network_selectable){label.append(select);d.append(label);const bridge=(o.networks||[]).find(n=>n.name==="bridge");if(bridge)select.value=bridge.id;}
    const ipLabel=document.createElement("label");ipLabel.textContent="Optional static IPv4 (leave blank for automatic)";
    const ip=document.createElement("input");ip.placeholder="e.g. 192.168.0.210";ipLabel.append(ip);
    const subnet=document.createElement("p");
    const updateNetwork=()=>{const n=(o.networks||[]).find(x=>x.id===select.value);ipLabel.hidden=!n?.static_ipv4;ip.disabled=!n?.static_ipv4;ip.value="";subnet.textContent=n?.ipv4_subnets?.length?"Destination IPv4 subnets: "+n.ipv4_subnets.join(", "):"";};
    if(o.network_selectable){d.append(ipLabel,subnet);select.onchange=updateNetwork;updateNetwork();}
    const multi=!o.dependent&&(o.source_networks||[]).length>1;
    const mappings=[];
    if(multi){
      const note=document.createElement("p");note.textContent="Map each archived network to a distinct existing user-defined bridge. Automatic addresses only; old aliases and static IPs are not copied.";d.append(note);
      for(const source of o.source_networks){const label=document.createElement("label");label.textContent=source+" → ";const pick=document.createElement("select");const blank=document.createElement("option");blank.value="";blank.textContent="Select destination network";pick.append(blank);for(const n of (o.networks||[]).filter(n=>n.driver==="bridge"&&n.name!=="bridge")){const option=document.createElement("option");option.value=n.id;option.textContent=n.name;pick.append(option);if(n.name===source)pick.value=n.id;}label.append(pick);d.append(label);mappings.push([source,pick]);}
    }
    const finish=()=>{d.close();d.remove();};
    const add=(title,desc,action,danger=false)=>{const b=document.createElement("button");b.textContent=title;b.className=danger?"danger":"secondary";b.onclick=()=>{const n=o.network_selectable&&(o.networks||[]).find(x=>x.id===select.value);const mapping=n?{restore_network:n.name,restore_network_id:n.id}:{};if(o.template_socket&&["Create and restore","Restore as new"].includes(title)){if(confirm("The archived Unraid template specifies /var/run/docker.sock but the saved Docker container did not contain this mount. Reconnect it with read-write access? This gives the container host-level Docker control.")){mapping.restore_template_socket=true;mapping.socket_confirmed=true;}}if(multi&&["Create and restore","Restore as new"].includes(title)){const entries=mappings.map(([source,pick])=>[source,(o.networks||[]).find(n=>n.id===pick.value)]);if(entries.some(([,n])=>!n)||new Set(entries.map(([,n])=>n.id)).size!==entries.length){alert("Select a distinct destination for every network.");return;}if(!confirm("Restore with these network attachments?\n"+entries.map(([source,n])=>source+" → "+n.name).join("\n")+"\nAutomatic addressing; review network access before starting."))return;mapping.restore_networks=Object.fromEntries(entries.map(([source,n])=>[source,{name:n.name,id:n.id}]));mapping.restore_networks_confirmed=true;}if(o.network_selectable&&select.value==="__create_bridge__"&&["Create and restore","Restore as new"].includes(title)){const name=prompt("New Docker bridge network name");if(!name)return;const subnet=prompt("Unused private IPv4 subnet in CIDR notation (for example 172.29.50.0/24 — verify before using)");if(!subnet)return;if(!confirm("Create bridge "+name+" on "+o.destination.server_name+" using "+subnet+"? Confirm it does not overlap any LAN, VPN or routed network. A created network is retained even if restoration fails."))return;mapping.restore_create_network={name:name.trim(),subnet:subnet.trim()};mapping.restore_create_network_confirmed=true;}const value=ip.disabled?"":ip.value.trim();if(value&&["Create and restore","Restore as new"].includes(title)){if(!confirm("Assign "+value+" on "+n.name+"? Confirm this IP is unused by all LAN devices and reserved outside DHCP. Docker checks cannot detect every LAN device."))return;mapping.restore_ipv4=value;mapping.restore_ipv4_confirmed=true;}finish();action(mapping);};const p=document.createElement("p");p.textContent=desc;d.append(b,p);};
    if(!o.dependent){
      add(o.existing?"Restore existing":"Create and restore",o.existing?"Keep existing configuration.":"Create on selected network.",n=>restoreBackupVersion(id,false,false,false,o.existing?{}:n));
      add("Restore as new","Separate name and data.",n=>restoreBackupVersion(id,true,false,false,n));
      if(o.existing&&!multi){add("Replace container","Preserve previous container and data; bridge only.",()=>restoreBackupVersion(id,false,true));add("Delete and replace","Permanent cleanup after creation; extra confirmation.",()=>restoreBackupVersion(id,false,true,true),true);}
    }
    if(o.group_count>1)add("Restore group","Complete supported dependency group.",()=>restoreBackupGroup(id));
    add("Cancel","Leave destination unchanged.",()=>{});
    d.addEventListener("cancel",e=>{e.preventDefault();finish();});document.body.append(d);d.showModal();
  }catch(e){flash(e.message,"bad");}
}

function reviewRestoreComparison(plan,allowEdit=false){
  return new Promise(resolve=>{
    if(!plan.comparison_digest||!Array.isArray(plan.comparison)||!plan.comparison.length){resolve(false);return;}
    const d=document.createElement("dialog");d.className="restore-storage-dialog restore-comparison-dialog";
    const heading=document.createElement("h3");heading.textContent="Review restore configuration";d.append(heading);
    const note=document.createElement("p");note.textContent="Destination: "+plan.destination.server_name+". Values below are visible, including environment secrets. Review carefully. Cancel to change settings through Restore.";d.append(note);
    const display=v=>v==null?"Not set":typeof v==="string"?v:JSON.stringify(v,null,2);
    const edits={};const readers=[];
    for(const member of plan.comparison){
      const h=document.createElement("h4");h.textContent=member.name+" · "+member.origin+" → "+plan.destination.server_name;d.append(h);
      const table=document.createElement("table");table.className="restore-comparison-table";
      const head=document.createElement("tr");
      for(const title of ["Setting","Original backup",...(member.current?["Current destination"]:[]),"Proposed restore"]){const th=document.createElement("th");th.textContent=title;head.append(th);}table.append(head);
      for(const key of Object.keys(member.original)){
        const row=document.createElement("tr");const label=document.createElement("th");label.textContent=key;row.append(label);
        const values=[member.original[key],...(member.current?[member.current[key]]:[]),member.proposed[key]];
        for(const [index,value] of values.entries()){
          const td=document.createElement("td");row.append(td);
          const fields={"Repository":"repository","CPU shares":"cpu_shares","CPU limit (nano CPUs)":"nano_cpus","Memory limit (bytes)":"memory"};
          if(allowEdit&&member.editable&&index===values.length-1&&(fields[key]||key==="Environment")){
            const reset=document.createElement("button");reset.type="button";reset.className="secondary";reset.textContent="Reset to backup";
            if(key==="Environment"){
              const entries=(value||[]).map(v=>{const i=v.indexOf("=");return [v.slice(0,i),v.slice(i+1)];});
              const old=Object.fromEntries((member.original[key]||[]).map(v=>{const i=v.indexOf("=");return [v.slice(0,i),v.slice(i+1)];}));
              const inputs=entries.map(([k,v])=>{const label=document.createElement("label");label.textContent=k;const input=document.createElement("input");input.type="text";input.value=v;label.append(input);td.append(label);return [k,input];});
              reset.onclick=()=>inputs.forEach(([k,input])=>{if(Object.hasOwn(old,k))input.value=old[k];});
              readers.push(()=>{const result=Object.fromEntries(inputs.map(([k,input])=>[k,input.value]));if(JSON.stringify(result)!==JSON.stringify(Object.fromEntries(entries)))edits.environment=result;});
            }else{
              const input=document.createElement("input");input.type=key==="Repository"?"text":"number";input.value=value??0;if(input.type==="number"){input.min="0";input.step="1";}td.append(input);
              reset.onclick=()=>{input.value=member.original[key]??0;};
              readers.push(()=>{if(input.value!==String(value??0)){if(!input.checkValidity()||!input.value.trim())throw Error("Invalid "+key);edits[fields[key]]=input.type==="number"?Number(input.value):input.value.trim();}});
            }
            td.append(reset);
          }else{const pre=document.createElement("pre");pre.textContent=display(value);td.append(pre);}
        }
        if(JSON.stringify(member.original[key])!==JSON.stringify(member.proposed[key]))row.className="restore-comparison-changed";
        table.append(row);
      }
      const wrapper=document.createElement("div");wrapper.className="restore-comparison-scroll";wrapper.append(table);d.append(wrapper);
      const storage=document.createElement("p");storage.textContent="Storage: "+member.storage.map(x=>x.path+" ("+(x.exists?"exists":"new")+")").join("; ");d.append(storage);
    }
    const finish=value=>{d.close();d.remove();resolve(value);};
    const approve=document.createElement("button");approve.className="primary";approve.textContent=allowEdit?"Validate edits / approve reviewed configuration":"Approve reviewed configuration";approve.onclick=()=>{try{for(const key of Object.keys(edits))delete edits[key];readers.forEach(read=>read());finish(Object.keys(edits).length?edits:true);}catch(e){alert(e.message);}};
    const cancel=document.createElement("button");cancel.className="secondary";cancel.textContent="Cancel / change settings";cancel.onclick=()=>finish(false);
    d.append(approve,cancel);d.addEventListener("cancel",e=>{e.preventDefault();finish(false);});document.body.append(d);d.showModal();
  });
}

let restoreManagerSession=0;
// getRandomValues is available on normal HTTP LAN origins; randomUUID is not.
function restoreRequestUUID(){
  const bytes=new Uint8Array(16);globalThis.crypto.getRandomValues(bytes);
  bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
  const hex=Array.from(bytes,b=>b.toString(16).padStart(2,"0")).join("");
  return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join("-");
}
async function openRestoreOptions(id){
  const v=catalogVersions.find(x=>x.id===id);if(!v)return;
  const root=$("restoreManager"),session=++restoreManagerSession;
  root.hidden=false;root.replaceChildren();root.scrollIntoView({block:"start"});
  const el=(tag,text,parent=root)=>{const x=document.createElement(tag);if(text!=null)x.textContent=text;parent.append(x);return x;};
  el("h2","Restore Manager");
  el("p",v.container_name+" · Backup origin: "+v.server_name+" · Available on: "+(catalogStorageServer?.server_name||"Unknown"));
  el("p","1. Select destination → 2. Prepare backup → 3. Configure → 4. Validate & restore").className="restore-manager-steps";
  const base={root:$("backupCatalogRoot").value.trim(),id:v.id,path:v.path};
  const local=catalogStorageServer;
  if(!local?.server_id){el("p","Refresh backup history first.");return;}
  const label=el("label","Restore destination");const select=el("select",null,label);
  for(const [id,name] of [["","Choose destination"],[local.server_id,local.server_name+" (current server)"],...state.servers.filter(s=>!s.local&&s.connected&&s.server_id!==local.server_id).map(s=>[s.server_id,s.server_name+" (paired server)"])]){const opt=el("option",name,select);opt.value=id;}
  const folderLabel=el("label","Backup folder on destination");const folder=el("input",null,folderLabel);folder.value=base.root;folderLabel.hidden=true;
  const consentLabel=el("label","Approve HTTP/rsync on trusted LAN (archive and unmasked settings may contain secrets)");consentLabel.className="restore-manager-check";const consent=el("input",null,consentLabel);consent.type="checkbox";consentLabel.prepend(consent);consentLabel.hidden=true;
  const status=el("div","Choose the server that will be modified.");status.setAttribute("role","status");
  const actions=el("div",null);actions.className="restore-manager-actions";
  const close=el("button","Close",actions);close.className="secondary";close.onclick=()=>{++restoreManagerSession;root.hidden=true;root.replaceChildren();};
  let revision=0,timer=null,transferring=false;
  const request=(route,payload)=>api("/api/restores/"+route,{method:"POST",body:JSON.stringify(payload)});
  function lock(on){select.disabled=folder.disabled=consent.disabled=close.disabled=on;}
  function changed(){
    const rev=++revision;clearTimeout(timer);status.replaceChildren();
    const remote=!!select.value&&select.value!==local.server_id;
    folderLabel.hidden=consentLabel.hidden=!remote;
    if(!select.value){status.textContent="Choose the server that will be modified.";return;}
    if(!remote){openRestoreConfiguration(id,null,base);return;}
    status.textContent="Checking backup on "+select.selectedOptions[0].textContent+"…";
    timer=setTimeout(()=>prepare(rev),300);
  }
  async function prepare(rev){
    const dest=select.value,path=folder.value.trim();
    if(!path){status.textContent="Enter a destination backup folder.";return;}
    try{
      const result=await request("remote-discovery",{...base,destination_server_id:dest,remote_root:path});
      if(session!==restoreManagerSession||rev!==revision)return;
      if(result.destination?.server_id!==dest)throw Error("Destination identity changed");
      status.replaceChildren();
      const target=result.destination;
      if(result.status==="verified_copy"){
        el("p","Verified backup ready on "+target.server_name,status);
        if(consent.checked){openRestoreConfiguration(id,{id:dest,name:target.server_name,root:path},base);return;}
        el("p","Approve trusted LAN communication to continue automatically.",status);return;
      }
      if(result.status!=="missing"){el("p","Backup cannot be selected safely: "+result.status,status);return;}
      el("p","Backup missing on "+target.server_name+". Transfer is required before configuration.",status);
      const send=el("button","Transfer backup to "+target.server_name,status);send.className="primary";send.disabled=!consent.checked;
      send.onclick=async()=>{
        if(transferring||rev!==revision||session!==restoreManagerSession||!consent.checked)return;
        transferring=true;lock(true);send.disabled=true;
        status.replaceChildren();
        const live=el("p","Submitting transfer request…",status);
        const bar=el("progress",null,status);bar.style.width="100%";bar.max=100;
        const metrics=el("p","Waiting for transfer statistics",status);
        const details=el("details",null,status);el("summary","Transfer log",details);const logs=el("pre","",details);
        try{
          const job=await request("remote-copy",{...base,destination_server_id:dest,remote_root:path,remote_confirmed:true});
          trackedBackupId=job.id;backupSeenActive.add(job.id);
          live.textContent="Transfer queued";
          async function poll(){
            if(session!==restoreManagerSession)return;
            try{
              const response=await api("/api/backups");const item=(response.jobs||[]).find(x=>x.id===job.id);
              if(item){live.textContent=item.status+" · "+(item.detail||item.phase);
                if(item.phase==="remote_transfer"&&item.units_total===100){bar.value=item.units_done||0;metrics.textContent=(item.units_done||0)+"% · "+formatBytes(item.transfer_bytes||0)+" / "+formatBytes(item.transfer_total_bytes||0)+(item.transfer_bytes_per_second?" · "+formatBytes(item.transfer_bytes_per_second)+"/s (average)":"")+(Number.isFinite(item.transfer_eta_seconds)?" · ~"+item.transfer_eta_seconds+"s remaining":"");}else{bar.removeAttribute("value");metrics.textContent=item.phase==="remote_verify"?"Transfer finished; verifying checksums":"Phase: "+item.phase;}
                logs.textContent=(item.events||[]).map(e=>e.phase+" · "+e.detail).join("\n");
                if(backupTerminal(item)){transferring=false;lock(false);
                  if(item.status==="completed"&&item.remote_status==="completed"){status.textContent="Transfer complete; rechecking archive…";await prepare(rev);}
                  else{bar.hidden=true;el("p","Transfer "+item.status+": "+(item.error||item.remote_status||"Unknown result")+". Original backup retained. Check operation history before retrying.",status);const retry=el("button","Check destination again",status);retry.className="secondary";retry.onclick=changed;}
                  return;
                }
              }
            }catch(e){live.textContent="Status unavailable: "+e.message;}
            setTimeout(poll,2000);
          }
          poll();
        }catch(e){transferring=false;lock(false);bar.hidden=true;live.textContent="Transfer request not confirmed";el("p",e.message+". Check operation history before retrying.",status);const retry=el("button","Check destination again",status);retry.className="secondary";retry.onclick=changed;}
      };
    }catch(e){if(session===restoreManagerSession&&rev===revision)status.textContent=e.message;}
  }
  select.onchange=()=>{consent.checked=false;changed();};folder.oninput=changed;consent.onchange=changed;
}
async function openRestoreConfiguration(id,remoteTarget=null,frozenBase=null){
  const v=catalogVersions.find(x=>x.id===id);if(!v)return;
  const root=$("restoreManager"),session=++restoreManagerSession;
  root.hidden=false;root.replaceChildren();root.scrollIntoView({block:"start"});
  const el=(tag,text,parent=root)=>{const x=document.createElement(tag);if(text!=null)x.textContent=text;parent.append(x);return x;};
  const heading=el("h2","Restore Manager");
  const steps=el("p","1. Configure → 2. Validate → 3. Approve & restore");steps.className="restore-manager-steps";
  el("p",v.container_name+" · "+v.server_name+" → "+(remoteTarget?.name||catalogStorageServer?.server_name||"Unknown")+(remoteTarget?" (remote destination)":" (current server)"));
  const error=el("p","Loading destination inventory…");error.setAttribute("role","status");
  const body=el("div",null);const controls=el("div",null);controls.className="restore-manager-actions";
  const close=el("button","Close",controls);close.className="secondary";close.onclick=()=>{++restoreManagerSession;root.hidden=true;root.replaceChildren();};
  const base=frozenBase||{root:$("backupCatalogRoot").value.trim(),id:v.id,path:v.path};
  const request=(route,payload)=>{if(remoteTarget){if(!["options","plan","group-plan","start"].includes(route))throw Error("Remote method not supported");return api("/api/restores/"+(route==="start"?"remote-start":"remote-plan-preview"),{method:"POST",body:JSON.stringify({...base,destination_server_id:remoteTarget.id,remote_root:remoteTarget.root,remote_confirmed:true,route,request_id:payload.remote_request_id,configuration:payload})});}return api("/api/restores/"+route,{method:"POST",body:JSON.stringify(payload)});};
  try{
    const o=await request("options",base);
    if(session!==restoreManagerSession)return;
    if(o.destination?.server_id!==(remoteTarget?.id||catalogStorageServer?.server_id))throw Error("Destination changed; refresh history");
    error.textContent="";
    const field=(parent,label,value="",type="text")=>{const l=el("label",label,parent);const i=el("input",null,l);i.type=type;if(type==="checkbox"){l.className="restore-manager-check";i.checked=!!value;l.prepend(i);}else i.value=value;return i;};
    const pick=(parent,label,options)=>{const l=el("label",label,parent);const i=el("select",null,l);for(const [value,name] of options){const a=el("option",name,i);a.value=value;}return i;};
    const section=(title,parent=body,collapsed=false)=>{const d=el("details",null,parent);d.open=!collapsed;el("summary",title,d);return d;};
    const methods=[];
    if(o.compose&&!remoteTarget&&o.existing)methods.push(["normal","Restore Compose service data — keep configuration"]);
    if(!o.dependent){if(!remoteTarget||!o.existing)methods.push(["normal",o.existing?"Restore existing — keep configuration":"Create and restore"]);methods.push(["new","Restore as new — isolated data"]);if(!remoteTarget&&o.existing&&(o.source_networks||[]).length<=1)methods.push(["replace","Replace — preserve original"],["delete","Delete and replace permanently"]);}
    if(!o.compose&&!remoteTarget&&o.group_count>1)methods.push(["group","Restore group"]);
    if(!methods.length)throw Error(o.compose?"Deploy the matching Compose service and stop it; restore data from the destination WebUI.":"No supported restoration method for this destination; use the destination WebUI for group recovery.");
    const destinationLabel=el("p","Selected destination: "+o.destination.server_name,body);destinationLabel.className="restore-manager-steps";
    const changeDestination=el("button","Change destination",body);changeDestination.className="secondary";changeDestination.onclick=()=>openRestoreOptions(id);
    if(remoteTarget)el("p","Remote restoration supports new containers and unused storage only. Other methods require the destination WebUI.",body);
    const basic=section("1. Destination and recovery method");
    if(o.compose)el("p","Compose data-only recovery. Keep the service stopped and suspend external orchestration. Compose files and project configuration are not restored.",basic);
    const method=pick(basic,"Restore method",methods);
    const name=field(basic,"New container name",v.container_name+"-recovered");
    const network=pick(basic,"Destination network",[["","Keep supported archived network"],...(o.networks||[]).map(n=>[n.id,n.name+" ("+n.driver+")"]),["create","Create private bridge"]]);
    const same=(o.networks||[]).find(n=>n.name===o.source_network);if(same)network.value=same.id;
    const ip=field(basic,"Optional static IPv4 (blank = automatic)");
    const ipConfirm=field(basic,"Confirm IP unused on LAN and excluded from DHCP",false,"checkbox");
    const netName=field(basic,"New bridge name");const subnet=field(basic,"New private IPv4 subnet");
    const netConfirm=field(basic,"Confirm subnet does not overlap LAN/VPN; created network retained on failure",false,"checkbox");
    const multi=!o.dependent&&(o.source_networks||[]).length>1;
    const mappings=multi?o.source_networks.map(source=>[source,pick(basic,"Map "+source,[["","Select network"],...(o.networks||[]).filter(n=>n.driver==="bridge"&&n.name!=="bridge").map(n=>[n.id,n.name])])]):[];
    for(const [source,i] of mappings){const n=(o.networks||[]).find(n=>n.name===source);if(n)i.value=n.id;}
    const multiConfirm=field(basic,"Approve all network mappings with automatic addressing",false,"checkbox");
    const socket=field(basic,"Reconnect socket from archived XML (grants host-level Docker control)",false,"checkbox");
    const adapt=field(basic,"Update HOST_HOSTNAME and HOST_CONTAINERNAME to destination",true,"checkbox");
    const settings=section("2. Compare and configure");
    const review=section("3. Review and safety approvals");review.hidden=true;
    const progress=section("4. Live restoration progress");progress.hidden=true;
    const validate=el("button","Validate configuration on "+o.destination.server_name,controls);validate.className="primary";
    const start=el("button","Start restoration on "+o.destination.server_name,controls);start.className="primary";start.disabled=true;start.hidden=true;validate.disabled=true;
    let draft=null,plan=null,readSettings=null,readApprovals=null,busy=false,jobId=null,revision=0,previewTimer=null,previewPending=false;
    const invalidate=()=>{revision++;start.disabled=true;start.hidden=true;validate.hidden=false;plan=null;review.hidden=true;review.replaceChildren();el("summary","3. Review and safety approvals",review);steps.textContent="1. Configure → 2. Validate → 3. Approve & restore";error.textContent="Configuration not validated. Complete settings, then validate.";};
    const visible=(i,on)=>{i.parentElement.hidden=!on;};
    const refreshBasic=()=>{
      const fresh=method.value==="new"||method.value==="normal"&&!o.existing;
      visible(name,method.value==="new");visible(network,fresh&&o.network_selectable);
      const n=(o.networks||[]).find(x=>x.id===network.value);
      visible(ip,fresh&&o.network_selectable&&!!n?.static_ipv4);visible(ipConfirm,!ip.parentElement.hidden);
      for(const i of [netName,subnet,netConfirm])visible(i,fresh&&o.network_selectable&&network.value==="create");
      for(const [,i] of mappings)visible(i,fresh&&multi);visible(multiConfirm,fresh&&multi);
      visible(socket,fresh&&o.template_socket);visible(adapt,method.value!=="group"&&(fresh||["replace","delete"].includes(method.value)));
    };
    const basicPayload=()=>{
      const p={...base,adapt_host_metadata:!adapt.parentElement.hidden&&adapt.checked};
      if(method.value==="new"){if(!name.value.trim())throw Error("Enter a new container name");p.alternate_name=name.value.trim();}
      if(["replace","delete"].includes(method.value))p.replace_container=true;
      if(method.value==="delete")p.permanent_replace=true;
      if(!socket.parentElement.hidden&&socket.checked){p.restore_template_socket=true;p.socket_confirmed=true;}
      if(!network.parentElement.hidden){
        const n=(o.networks||[]).find(x=>x.id===network.value);
        if(n){p.restore_network=n.name;p.restore_network_id=n.id;if(!ip.parentElement.hidden&&ip.value.trim()){p.restore_ipv4=ip.value.trim();p.restore_ipv4_confirmed=ipConfirm.checked;}}
        if(network.value==="create"){p.restore_create_network={name:netName.value.trim(),subnet:subnet.value.trim()};p.restore_create_network_confirmed=netConfirm.checked;}
      }
      if(!multiConfirm.parentElement.hidden){p.restore_networks=Object.fromEntries(mappings.map(([source,i])=>{const n=(o.networks||[]).find(n=>n.id===i.value);if(!n)throw Error("Map every archived network");return [source,{name:n.name,id:n.id}];}));p.restore_networks_confirmed=multiConfirm.checked;}
      return p;
    };
    const stable=v=>v&&typeof v==="object"?Array.isArray(v)?v.map(stable):Object.fromEntries(Object.keys(v).sort().map(k=>[k,stable(v[k])])):v;
    const fmt=(key,v)=>{
      if(v==null||v==="")return "Not set";
      if(key==="Ports")return Object.entries(v).flatMap(([k,bs])=>(bs||[]).map(b=>(!b.HostIp||b.HostIp==="0.0.0.0"?"All interfaces":b.HostIp)+":"+b.HostPort+" → "+k)).join("\n")||"Not published";
      if(key==="Runtime dependencies")return v.map(d=>d.source+" → "+d.target+" ("+d.mode+")").join("\n")||"None recorded";
      if(key==="Mounts")return v.map(m=>m.source+" → "+m.target+" ("+m.mode+")").join("\n")||"None";
      if(key==="Restart policy")return v.Name||"no";
      if(key==="Memory limit (bytes)"||key==="CPU limit (nano CPUs)")return v===0?"Unlimited":key.startsWith("Memory")?(v/1048576)+" MiB":(v/1e9)+" CPUs";
      if(typeof v==="object")return Array.isArray(v)?v.join("\n")||"None":Object.entries(v).map(([k,x])=>k+": "+String(x)).join("\n");
      return String(v);
    };
    function renderSettings(p){
      settings.replaceChildren();el("summary","2. Compare and configure",settings);
      const storage=[],ports=[],editReaders=[];
      if(p.alternate)for(const [source,target] of Object.entries(p.storage_map||{}))storage.push([source,field(settings,"Original storage: "+source,target)]);
      if(p.alternate||p.network_selected)for(const key of (p.network_selected&&p.network_driver!=="bridge"?[]:p.port_options||[])){
        const original=p.comparison?.[0]?.original?.Ports?.[key]||[];
        ports.push([key,field(settings,"Host port for "+key+" · original "+(original.map(b=>b.HostPort).join(", ")||"not published")+" (blank disables)",p.port_bindings?.[key]?.[0]?.HostPort||(!draft?.alternate_ports&&original.length===1?original[0].HostPort:""),"number")]);
      }
      for(const m of p.comparison||[]){
        el("h4",m.name,settings);
        const access=section("Application ports and runtime dependencies · "+m.name,settings);
        const driver=m.network_driver||p.network_driver||"";
        const mode=m.proposed["Network mode"];
        const direct=["ipvlan","macvlan"].includes(driver);
        const service=m.proposed["Service ports"]||[];
        el("p",direct?"Direct container IP access; host port publication is not used.":mode==="host"?"Host networking: services use the server IP directly.":mode==="none"?"No network access.":mode.startsWith("container:")?"Shared network namespace: review provider ports.":"Bridge networking: access through published host ports.",access);
        for(const key of service){const bs=m.proposed.Ports?.[key]||[];const ip=typeof m.proposed.IPv4==="string"&&/^\\d+\\.\\d+\\.\\d+\\.\\d+$/.test(m.proposed.IPv4)?m.proposed.IPv4:null;const port=key.split("/")[0];let hint=direct?(ip?ip+":"+port:"Container IP after startup:"+port):mode==="host"?(p.destination.lan_ip||"Server IP")+":"+port:bs.map(b=>(b.HostIp&&b.HostIp!=="0.0.0.0"?b.HostIp:p.destination.lan_ip||"Server IP")+":"+b.HostPort).join(", ");el("p",key+" · "+(hint||"No published endpoint")+" (expected; not connectivity tested)",access);}
        if(!service.length)el("p","No declared service ports in Docker metadata; application may still listen on other ports.",access);
        const deps=m.proposed["Runtime dependencies"]||[];
        for(const dep of deps)el("p",dep.kind+" · "+dep.source+" → "+dep.target+" ("+dep.mode+")",access);
        const missing=(m.original["Runtime dependencies"]||[]).filter(x=>!deps.some(y=>y.kind===x.kind&&y.target===x.target));
        for(const dep of missing)el("p","WARNING: archived runtime dependency missing from proposed configuration: "+dep.target,access);
        if(m.template_socket&&!deps.some(x=>x.kind==="docker_socket"))el("p","WARNING: archived XML requests Docker socket but proposed container does not include it. For eligible new containers enable the socket option above; otherwise review manually.",access);
        if(!deps.length&&!missing.length&&!m.template_socket)el("p","No supported host runtime dependencies recorded.",access);
        const table=el("table",null,settings);table.className="restore-comparison-table";
        const head=el("tr",null,table);for(const title of ["Setting","Original backup",...(m.current?["Current destination"]:[]),"Proposed"])el("th",title,head);
        const advanced=section("Advanced settings · "+m.name,settings,true);
        const advTable=el("table",null,advanced);advTable.className="restore-comparison-table";
        const envSection=section("Environment variables · "+m.name+" (visible values)",settings,true);
        const envTable=el("table",null,envSection);envTable.className="restore-comparison-table";
        const envMap=xs=>Object.fromEntries((xs||[]).map(x=>{const i=x.indexOf("=");return [x.slice(0,i),x.slice(i+1)];}));
        const old=envMap(m.original.Environment),cur=envMap(m.current?.Environment),proposed=envMap(m.proposed.Environment),envInputs=[];
        for(const k of [...new Set([...Object.keys(old),...Object.keys(cur),...Object.keys(proposed)])].sort()){
          const row=el("tr",null,envTable);el("th",k,row);el("td",old[k]??"Not set",row);if(m.current)el("td",cur[k]??"Not set",row);
          const td=el("td",null,row);if(m.editable&&Object.hasOwn(proposed,k))envInputs.push([k,field(td,"",proposed[k])]);else td.textContent=proposed[k]??"Not set";
        }
        if(m.editable)editReaders.push(e=>{const vals=Object.fromEntries(envInputs.map(([k,i])=>[k,i.value]));if(JSON.stringify(stable(vals))!==JSON.stringify(stable(proposed)))e.environment=vals;});
        const editable={"Repository":"repository","CPU shares":"cpu_shares","CPU limit (nano CPUs)":"nano_cpus","Memory limit (bytes)":"memory"};
        for(const key of Object.keys(m.original)){
          if(key==="Environment")continue;
          const tableTarget=["Name","Repository","Exact image ID","Network mode","Network attachments","IPv4","Service ports","Ports","Mounts","Runtime dependencies","Restart policy"].includes(key)?table:advTable;
          const row=el("tr",null,tableTarget);el("th",key,row);
          el("td",fmt(key,m.original[key]),row);if(m.current)el("td",fmt(key,m.current[key]),row);
          const td=el("td",null,row);
          if(m.editable&&editable[key]){
            const val=m.proposed[key]??0,i=field(td,"",val,key==="Repository"?"text":"number");
            editReaders.push(e=>{if(i.value!==String(val))e[editable[key]]=key==="Repository"?i.value.trim():Number(i.value);});
          }else td.textContent=fmt(key,m.proposed[key]);
          if(key==="Ports"?fmt(key,m.original[key])!==fmt(key,m.proposed[key]):JSON.stringify(stable(m.original[key]))!==JSON.stringify(stable(m.proposed[key])))row.className="restore-comparison-changed";
        }
      }
      readSettings=p0=>{
        const p={...p0};
        if(storage.length)p.alternate_storage=Object.fromEntries(storage.map(([k,i])=>[k,i.value.trim()]));
        if(storage.length||draft?.alternate_name||draft?.restore_network||draft?.restore_networks||draft?.restore_create_network)p.alternate_ports=Object.fromEntries(ports.filter(([,i])=>i.value!=="").map(([k,i])=>[k,Number(i.value)]));
        const edits={...(p.configuration_edits||{})};editReaders.forEach(fn=>fn(edits));if(Object.keys(edits).length)p.configuration_edits=edits;
        return p;
      };
    }
    function renderApprovals(p){
      review.hidden=false;review.open=true;review.replaceChildren();el("summary","3. Review and safety approvals",review);
      el("p","Server validation passed for the displayed configuration. Review all changes before starting.",review);
      el("p","Destination: "+p.destination.server_name+" · "+(p.container||p.containers?.join(" → ")),review);
      const approved=field(review,"I approve this exact configuration and destination",false,"checkbox");
      const cross=remoteTarget||p.cross_server||method.value==="group"?field(review,"Confirm source is fenced before manual startup; keep Unraid autostart disabled",false,"checkbox"):null;
      const dep=p.recreate&&p.socket?field(review,"Approve Docker socket access (host-level Docker control)",false,"checkbox"):null;
      const modules=p.recreate&&p.modules?field(review,"Approve read-only host kernel modules",false,"checkbox"):null;
      const groupDep=p.runtime_dependencies?field(review,"Approve archived runtime dependencies including Docker socket / kernel modules",false,"checkbox"):null;
      const existing=p.existing_container_id?field(review,"Approve data-only restore into the identified existing container, preserving its configuration",false,"checkbox"):null;
      if(p.existing_paths?.length)el("p","Existing directories: "+p.existing_paths.join(", "),review);
      const policy=!remoteTarget&&p.cross_server&&p.existing_paths?.length&&!p.existing_container_id&&!p.replace_id?pick(review,"Existing data policy",[["preserve","Preserve original data"],["delete","Delete previous data after recreation"]]):null;
      const deletion=policy?field(review,"For deletion type DELETE ORIGINAL DATA (not runtime-health-tested)") :null;
      const replacement=p.replace_id?field(review,"Type REPLACE CONTAINER — original stopped and renamed; never start it against restored data"):null;
      const permanent=method.value==="delete"?field(review,"Type DELETE PREVIOUS CONTAINER — irreversible removal of original writable layer and approved appdata after stopped recreation; backup retained"):null;
      if(policy&&deletion){const sync=()=>{deletion.parentElement.hidden=policy.value!=="delete";if(policy.value!=="delete")deletion.value="";};policy.addEventListener("change",sync);sync();}
      readApprovals=()=>{
        if(!approved.checked||[cross,dep,modules,groupDep,existing].some(i=>i&&!i.checked))throw Error("Complete all applicable approvals");
        if(replacement&&replacement.value!=="REPLACE CONTAINER"||permanent&&permanent.value!=="DELETE PREVIOUS CONTAINER"||policy?.value==="delete"&&deletion.value!=="DELETE ORIGINAL DATA")throw Error("Enter the exact destructive confirmation phrase");
        return {confirmed:true,destination_server_id:p.destination.server_id,comparison_digest:p.comparison_digest,socket_confirmed:!!dep?.checked||!!draft.socket_confirmed,modules_confirmed:!!modules?.checked,runtime_confirmed:!!groupDep?.checked,cross_server_confirmed:!!cross?.checked,preserve_existing_paths:(p.cross_server||p.replace_id)?(p.existing_paths||[]).slice().sort():[],existing_storage_policy:policy?.value||"preserve",delete_confirmation:deletion?.value||"",existing_container_id:p.existing_container_id||"",existing_container_confirmed:!!existing?.checked,alternate_confirmed:!!p.alternate,replace_container_id:p.replace_id||"",replace_confirmation:replacement?.value||"",permanent_confirmation:permanent?.value||""};
      };
      const ready=()=>{try{readApprovals();start.disabled=false;}catch{start.disabled=true;}};
      review.oninput=ready;review.onchange=ready;ready();
    }
    async function loadPreview(){
      const rev=revision;previewPending=true;validate.disabled=true;error.textContent="Preparing configuration preview (not final validation)…";
      try{
        const p=basicPayload();const result=await request(method.value==="group"?"group-plan":"plan",p);
        if(session!==restoreManagerSession||rev!==revision)return;
        if(result.destination?.server_id!==o.destination.server_id)throw Error("Destination changed");
        draft=p;renderSettings(result);settings.open=true;error.textContent="Complete the proposed settings below, then select Validate configuration.";
      }catch(e){if(session===restoreManagerSession&&rev===revision){draft=null;readSettings=null;error.textContent="Configuration preview blocked: "+e.message;settings.replaceChildren();el("summary","2. Compare and configure",settings);el("p",e.message,settings);const retry=el("button","Retry configuration preview",settings);retry.className="secondary";retry.onclick=()=>{retry.disabled=true;loadPreview();};}}
      finally{if(session===restoreManagerSession&&rev===revision){previewPending=false;validate.disabled=!draft;}}
    }
    basic.addEventListener("input",()=>{refreshBasic();invalidate();draft=null;readSettings=null;validate.disabled=true;settings.replaceChildren();el("summary","2. Compare and configure",settings);el("p","Preparing updated settings. Previous detailed edits are reset when the recovery method or network changes.",settings);clearTimeout(previewTimer);previewTimer=setTimeout(loadPreview,350);});
    settings.addEventListener("input",invalidate);
    refreshBasic();loadPreview();
    validate.onclick=async()=>{
      if(busy||previewPending||!draft||!readSettings)return;busy=true;validate.disabled=true;start.disabled=true;error.textContent="Validating final configuration…";
      try{
        const rev=revision;
        const p=draft&&readSettings?readSettings(draft):basicPayload();
        const result=await request(method.value==="group"?"group-plan":"plan",p);
        if(session!==restoreManagerSession||rev!==revision)return;
        if(result.destination?.server_id!==o.destination.server_id)throw Error("Destination changed");
        draft=p;plan=result;renderSettings(result);
        if(remoteTarget&&(!result.recreate||result.replace_id||result.existing_paths?.length||method.value==="group"||method.value==="delete")){review.hidden=false;review.open=true;review.replaceChildren();el("summary","3. Remote validation result",review);el("p","This method requires the destination WebUI. Remote execution currently requires a new container and unused storage.",review);start.hidden=true;start.disabled=true;error.textContent="Remote plan validated; execution restricted.";return;}
        renderApprovals(result);validate.hidden=true;start.hidden=false;steps.textContent="1. Configured ✓ → 2. Validated ✓ → 3. Approve & restore";error.textContent="Configuration validated. Complete the safety approvals below to enable Start restoration.";review.scrollIntoView({block:"nearest"});
      }catch(e){error.textContent="Validation failed: "+e.message;}finally{busy=false;validate.disabled=previewPending||!draft;}
    };
    start.onclick=async()=>{
      if(busy||!plan||!draft)return;busy=true;start.disabled=true;validate.disabled=true;
      try{
        const approvals=readApprovals();const p={...draft,...approvals};
        if(remoteTarget){p.remote_request_id=restoreRequestUUID();}
        body.inert=true;close.disabled=true;
        let job;try{job=await request(method.value==="group"?"group-start":"start",p);}catch(e){if(!remoteTarget)throw e;job={id:null,status:"unconfirmed"};}
        jobId=job.id;if(!remoteTarget){trackedBackupId=jobId;backupSeenActive.add(jobId);}error.textContent=remoteTarget?"Remote request "+p.remote_request_id+" submitted; checking destination status.":"Restore started.";
        basic.hidden=settings.hidden=review.hidden=changeDestination.hidden=true;progress.hidden=false;progress.open=true;validate.hidden=start.hidden=true;
        const status=el("p","Queued",progress);const bar=el("progress",null,progress);const log=el("pre","",progress);
        const poll=async()=>{if(session!==restoreManagerSession)return;try{const result=remoteTarget?await api("/api/restores/remote-status",{method:"POST",body:JSON.stringify({destination_server_id:remoteTarget.id,request_id:p.remote_request_id})}):await api("/api/backups");const j=remoteTarget?result:(result.jobs||[]).find(x=>x.id===jobId);if(j){if(j.status==="not_found"){status.textContent="Request not confirmed on destination. Do not resubmit until you check destination history. Request "+p.remote_request_id;setTimeout(poll,4000);return;}status.textContent=j.status+" · "+j.phase+" · "+(j.detail||j.error||"");if(Number.isFinite(j.units_done)&&j.units_total>0){bar.max=j.units_total;bar.value=j.units_done;}else bar.removeAttribute("value");log.textContent=(j.events||[]).map(e=>e.phase+" · "+e.detail).join("\n");if(backupTerminal(j)){bar.hidden=true;if(remoteTarget){for(const report of j.configuration_reports||[]){el("h4","Configuration verification · "+report.container,progress);for(const [k,v] of Object.entries(report.checks||{}))el("p",k+" — "+v,progress);}}else await loadBackupHistory();return;}}}catch(e){status.textContent="Status unavailable: "+e.message;}setTimeout(poll,2000);};poll();
      }catch(e){invalidate();error.textContent="Restore not started: "+e.message;validate.disabled=false;}finally{busy=false;body.inert=false;close.disabled=false;}
    };
  }catch(e){error.textContent=e.message;}
}
