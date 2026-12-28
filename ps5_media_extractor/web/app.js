const SESSION_TOKEN = document.querySelector('meta[name="ps5-token"]')?.content || "";
let appState = null;
let mediaCache = null;
let savesCache = null;
let labCache = null;
let verifyMap = {};
let settingsLoaded = false;
let appClosed = false;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function fmtSize(b) {
  let v = Math.max(0, Number(b) || 0);
  for (const u of ["B","KiB","MiB","GiB","TiB"]) {
    if (v < 1024 || u === "TiB") return u === "B" ? `${Math.round(v)} B` : `${v.toFixed(2)} ${u}`;
    v /= 1024;
  }
  return `${b} B`;
}
function fmtEta(s) {
  if (s === null || s === undefined || s < 0) return "--:--";
  const m = Math.floor(s / 60), sec = Math.floor(s % 60);
  return `${String(m).padStart(2,"0")}:${String(sec).padStart(2,"0")}`;
}
async function api(url, method="GET", body=null) {
  const opts = { method, headers: { "X-PS5-Token": SESSION_TOKEN } };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(url, opts);
  const data = await r.json();
  if (!r.ok || data.error) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}
function showMsg(text, kind="ok") {
  const box = document.getElementById("msgBanner");
  if (!text) { box.classList.add("hidden"); return; }
  box.className = `banner ${kind}`;
  box.textContent = text;
  box.classList.remove("hidden");
}
function switchTab(name) {
  document.querySelectorAll("nav button").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll("main > section").forEach(s => s.classList.toggle("hidden", s.id !== `tab-${name}`));
  if (name === "media") { loadMedia(); loadJxrOverview(); }
  if (name === "saves") loadSaves();
  if (name === "audit") loadAudit();
  if (name === "restore") loadRestore();
  if (name === "garlic") { loadGarlicStatus(true); loadLab(); }
}
function toggleAll(cls, checked) {
  document.querySelectorAll(`.${cls}`).forEach(cb => { cb.checked = checked; });
}

async function pollState() {
  if (appClosed) return;
  try {
    const prevBusy = appState?.task?.busy;
    const prevConn = appState?.connected;
    appState = await api("/api/state");
    renderState();
    if ((prevBusy && !appState.task.busy) || (!prevConn && appState.connected)) {
      const active = document.querySelector("nav button.active")?.dataset?.tab;
      if (active === "media") { loadMedia(); loadJxrOverview(); }
      if (active === "saves") loadSaves();
      if (active === "audit") loadAudit();
      if (active === "restore") loadRestore();
    }
    if (prevBusy && !appState.task.busy) {
      loadGarlicStatus(true);
      loadLab();
    }
  } catch (e) { /* servidor cerrando */ }
  if (!appClosed) setTimeout(pollState, appState?.task?.busy ? 450 : 2000);
}

function renderState() {
  const s = appState;
  const pill = document.getElementById("connPill");
  const discBtn = document.getElementById("btnDisconnect");
  const activeCard = document.getElementById("activeSessionCard");

  if (s.connected && s.console) {
    pill.textContent = `Conectada: ${s.console.name} (${s.console.host}) · Solo Lectura`;
    pill.className = "pill ok";
    discBtn.classList.remove("hidden");
    activeCard.style.display = "block";
  } else if (s.restore_active) {
    pill.textContent = "Servidor de Restauración Activo";
    pill.className = "pill warn";
    discBtn.classList.add("hidden");
    activeCard.style.display = "none";
  } else {
    pill.textContent = "Desconectada";
    pill.className = "pill";
    discBtn.classList.add("hidden");
    activeCard.style.display = "none";
  }

  document.getElementById("powerBanner").classList.toggle("hidden", !s.task.power_prompt);
  const tBox = document.getElementById("taskBanner");
  if (s.task.busy) {
    tBox.classList.remove("hidden");
    document.getElementById("taskTitle").textContent = s.task.title || "Trabajando...";
    const meta = [];
    if (s.task.total > 0) meta.push(`${s.task.completed}/${s.task.total}`);
    if (s.task.speed_mbps > 0) meta.push(`${s.task.speed_mbps} MB/s`);
    if (s.task.eta_seconds !== null) meta.push(`ETA ${fmtEta(s.task.eta_seconds)}`);
    document.getElementById("taskMeta").textContent = meta.join(" · ");
    document.getElementById("taskBar").style.width = `${s.task.percent || 15}%`;
    document.getElementById("taskDetail").textContent = s.task.detail || "";
  } else {
    tBox.classList.add("hidden");
    if (s.task.error) showMsg(s.task.error, "error");
    else if (s.task.last_summary) showMsg(s.task.last_summary, "ok");
  }

  const canLive = s.connected && !s.task.busy;
  ["btnMediaAll","btnMediaSel","btnSavesAll","btnSavesSel"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = !canLive;
  });
  document.getElementById("btnStopRestore").classList.toggle("hidden", !s.restore_active);
  updateRestoreBtn();

  document.getElementById("btnCancelJob")?.classList.toggle("hidden", !s.job_cancellable);
  ["btnLabDecrypt", "btnLabResign", "btnConvertJxr"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = Boolean(s.task.busy);
  });

  renderConsoles(s.consoles || []);

  const daBox = document.getElementById("deviceAuthBox");
  if (s.device_auth) {
    daBox.classList.remove("hidden");
    daBox.innerHTML = `Código de GarlicSaves: <strong style="font-size:18px">${esc(s.device_auth.user_code)}</strong> — ` +
      `<a href="${esc(s.device_auth.verification_uri)}" target="_blank" style="color:#79c0ff">Abrir página de autorización</a>`;
  } else {
    daBox.classList.add("hidden");
  }
  const gdaBox = document.getElementById("garlicDeviceCodeBox");
  const odaBox = document.getElementById("onbDeviceCodeBox");
  if (odaBox) {
    odaBox.classList.toggle("hidden", !s.device_auth);
    if (s.device_auth) odaBox.innerHTML = daBox.innerHTML;
  }

  if (gdaBox) {
    gdaBox.classList.toggle("hidden", !s.device_auth);
    if (s.device_auth) gdaBox.innerHTML = daBox.innerHTML;
  }

  if (!settingsLoaded && s.settings) {
    settingsLoaded = true;
    document.getElementById("setOutDir").value = s.settings.output_dir || "";
    document.getElementById("setBakDir").value = s.settings.backup_dir || "";
    document.getElementById("setHistory").value = s.settings.keep_history ?? 3;
    document.getElementById("setOracleMode").value = s.settings.use_remote_oracle ? "remote" : "local";
    document.getElementById("setServerUrl").value = s.settings.server_url || "";
    document.getElementById("setOracleHost").value = s.settings.oracle_host || "";
    document.getElementById("setOraclePort").value = s.settings.oracle_port || 9022;
  }
  const extBox = document.getElementById("externalConfigsBox");
  if ((s.external_configs || []).length) {
    extBox.innerHTML = s.external_configs.map((c, idx) =>
      `<div class="row" style="margin-bottom:6px"><span class="pill">Detectado: ${esc(c.label)} ${c.authorized_user ? `(${esc(c.authorized_user)})` : ""}</span>` +
      `<button class="btn sec" onclick="importExternal(${idx})">Importar credenciales</button></div>`
    ).join("");
  } else extBox.innerHTML = "";

  // Asistente de primera vez (después de extBox para heredar detecciones de SaveGarage/GarlicTransfer)
  const onb = document.getElementById("onboardingCard");
  if (onb && s.settings) {
    const needsSetup = !s.settings.configured || (s.settings.use_remote_oracle && !s.settings.has_worker_key);
    onb.classList.toggle("hidden", !needsSetup);
    if (needsSetup) {
      const oOut = document.getElementById("onbOutDir");
      const oBak = document.getElementById("onbBakDir");
      if (oOut && !oOut.value) oOut.value = s.settings.output_dir || "Descargas_PS5";
      if (oBak && !oBak.value) oBak.value = s.settings.backup_dir || "Backups_PS5";
      const obExt = document.getElementById("onbExternalBox");
      if (obExt) obExt.innerHTML = extBox.innerHTML;
    }
  }

  const lBox = document.getElementById("logsBox");
  lBox.innerHTML = (s.logs || []).map(l =>
    `<div><span style="color:#627591">[${esc(l.ts)}]</span> <span style="${l.level==='error'?'color:#ff7b72':''}">${esc(l.msg)}</span></div>`
  ).join("");
  lBox.scrollTop = lBox.scrollHeight;
}


function renderConsoles(list) {
  const box = document.getElementById("consolesBox");
  if (!list.length) return;
  box.innerHTML = list.map((c, i) => `
    <div class="stat" style="margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
      <div>
        <strong>${esc(c.name)}</strong> <span class="badge ${c.paired?'b-ok':'b-new'}">${c.paired?'Recordada':'Primera vez'}</span>
        <div style="font-size:12px;color:var(--muted);margin-top:3px">IP: ${esc(c.host)} · ID: ${esc(c.hostId)} · FW: ${esc(c.firmware)}</div>
      </div>
      <div class="row">
        ${(!c.paired && !c.has_external_db) ? `
          <button class="btn sec" onclick="pairConsole(${i})">Emparejar desde PS5</button>
          <button class="btn sec" onclick="promptAccountId('${esc(c.hostId)}')">Usar Account ID</button>
        ` : ""}
        <button class="btn ok" ${appState.connected||appState.task.busy?'disabled':''} onclick="connectConsole(${i})">Conectar (Solo Lectura)</button>
      </div>
    </div>
  `).join("");
}

async function scanConsoles(manual=false) {
  showMsg("");
  try {
    const ip = manual ? document.getElementById("manualIp").value.trim() : "";
    const res = await api("/api/scan", "POST", { manual_ip: ip });
    if (!res.consoles.length) {
      document.getElementById("consolesBox").textContent = "No se encontró ninguna PS5 encendida en el menú principal.";
    } else renderConsoles(res.consoles);
  } catch (e) { showMsg(e.message, "error"); }
}
async function pairConsole(idx) {
  try { await api("/api/pair", "POST", { console: appState.consoles[idx] }); }
  catch (e) { showMsg(e.message, "error"); }
}
async function promptAccountId(hostId) {
  const acc = prompt("Introduce tu PSN Account ID en decimal (se guardará únicamente como hash SHA-256):");
  if (!acc) return;
  try { await api("/api/account-id", "POST", { host_id: hostId, account_id: acc }); scanConsoles(); }
  catch (e) { showMsg(e.message, "error"); }
}
async function connectConsole(idx) {
  showMsg("");
  try { await api("/api/connect", "POST", { console: appState.consoles[idx] }); }
  catch (e) { showMsg(e.message, "error"); }
}
async function disconnectConsole() {
  try { await api("/api/disconnect", "POST", {}); showMsg("Sesión cerrada limpiamente (DisconnectPS5 0x94).", "ok"); }
  catch (e) { showMsg(e.message, "error"); }
}

async function loadMedia() {
  const fav = document.getElementById("mediaFav").checked ? "1" : "0";
  const sdr = document.getElementById("mediaSdr").checked ? "1" : "0";
  const mt = document.getElementById("mediaType").value;
  mediaCache = await api(`/api/media?favorites=${fav}&sdr=${sdr}&type=${encodeURIComponent(mt)}`);
  const stats = document.getElementById("mediaStats");
  if (!mediaCache.available) {
    stats.innerHTML = `<div class="stat"><div class="label">Sin catálogo</div><div class="val">Conecta tu PS5 primero</div></div>`;
    document.getElementById("mediaBody").innerHTML = "";
    return;
  }
  const s = mediaCache.summary;
  stats.innerHTML = `
    <div class="stat"><div class="label">En catálogo (${mediaCache.live?'En vivo':'Caché offline'})</div><div class="val">${s.total_files} (${fmtSize(s.total_bytes)})</div></div>
    <div class="stat"><div class="label">Ya en PC</div><div class="val" style="color:#7ee787">${s.existing_files}</div></div>
    <div class="stat"><div class="label">Nuevos por bajar</div><div class="val" style="color:#79c0ff">${s.pending_files} (${fmtSize(s.pending_bytes)})</div></div>
    <div class="stat"><div class="label">Favoritos marcados</div><div class="val">${s.favorites_count}</div></div>
  `;
  renderMediaTable();
  loadJxrOverview();
}
function renderMediaTable() {
  if (!mediaCache?.available) return;
  const q = document.getElementById("mediaSearch").value.trim().toLowerCase();
  const rows = mediaCache.games.filter(g => !q || g.game_name.toLowerCase().includes(q) || g.title_id.toLowerCase().includes(q));
  document.getElementById("mediaBody").innerHTML = rows.map(g => `
    <tr>
      <td><input type="checkbox" class="mchk" value="${esc(g.title_id)}"></td>
      <td><code>${esc(g.title_id)}</code></td>
      <td>${esc(g.game_name)}</td>
      <td>${g.photos}</td><td>${g.videos}</td>
      <td>${g.existing_files}/${g.total_files}</td>
      <td>${g.pending_files ? `<span class="badge b-new">${g.pending_files} (${fmtSize(g.pending_bytes)})</span>` : `<span class="badge b-ok">Al día</span>`}</td>
    </tr>
  `).join("") || `<tr><td colspan="7" style="color:var(--muted)">Sin elementos que coincidan.</td></tr>`;
}
async function downloadMedia(onlySelected) {
  const games = onlySelected ? [...document.querySelectorAll(".mchk:checked")].map(x => x.value) : null;
  if (onlySelected && !games.length) { showMsg("Marca al menos un juego.", "error"); return; }
  try {
    await api("/api/media/download", "POST", {
      games,
      media_type: document.getElementById("mediaType").value,
      favorites_only: document.getElementById("mediaFav").checked,
      include_sdr: document.getElementById("mediaSdr").checked,
    });
  } catch (e) { showMsg(e.message, "error"); }
}

async function loadSaves() {
  savesCache = await api("/api/saves");
  const stats = document.getElementById("savesStats");
  if (!savesCache.available) {
    stats.innerHTML = `<div class="stat"><div class="label">Sin catálogo</div><div class="val">Conecta tu PS5 primero</div></div>`;
    document.getElementById("savesBody").innerHTML = "";
    return;
  }
  const s = savesCache.summary;
  stats.innerHTML = `
    <div class="stat"><div class="label">Total partidas</div><div class="val">${s.total} (${fmtSize(s.total_bytes)})</div></div>
    <div class="stat"><div class="label">Al día</div><div class="val" style="color:#7ee787">${s.synced}</div></div>
    <div class="stat"><div class="label">Modificadas</div><div class="val" style="color:#f2cc60">${s.outdated}</div></div>
    <div class="stat"><div class="label">Pendientes</div><div class="val" style="color:#79c0ff">${s.pending_count} (${fmtSize(s.pending_bytes)})</div></div>
  `;
  const uSel = document.getElementById("saveUser");
  const prev = uSel.value;
  uSel.innerHTML = `<option value="">Todos los usuarios</option>` +
    savesCache.users.map(u => `<option value="${esc(u.user_id_hex)}">${esc(u.name)} [${esc(u.user_id_hex)}]</option>`).join("");
  uSel.value = prev;
  renderSavesTable();
}
function renderSavesTable() {
  if (!savesCache?.available) return;
  const q = document.getElementById("saveSearch").value.trim().toLowerCase();
  const u = document.getElementById("saveUser").value;
  const p = document.getElementById("savePlat").value;
  const rows = savesCache.entries.filter(e =>
    (!q || e.game_name.toLowerCase().includes(q) || e.title_id.toLowerCase().includes(q)) &&
    (!u || e.user_id_hex === u) && (!p || e.platform === p)
  );
  const badge = st => st === "synced" ? `<span class="badge b-ok">AL DÍA</span>` :
    st === "outdated" ? `<span class="badge b-warn">CAMBIÓ</span>` : `<span class="badge b-new">NUEVA</span>`;
  document.getElementById("savesBody").innerHTML = rows.map(e => `
    <tr>
      <td><input type="checkbox" class="schk" value="${e.entry_id}"></td>
      <td>${badge(e.status)}</td>
      <td>${esc(e.platform)}</td>
      <td><code>${esc(e.title_id)}</code></td>
      <td>${esc(e.game_name)}</td>
      <td>${esc(e.user_name)}</td>
      <td>${esc(e.modified)}</td>
      <td>${fmtSize(e.size)}</td>
    </tr>
  `).join("") || `<tr><td colspan="8" style="color:var(--muted)">Sin partidas que coincidan.</td></tr>`;
}
async function backupSaves(onlySelected) {
  const entry_ids = onlySelected ? [...document.querySelectorAll(".schk:checked")].map(x => Number(x.value)) : null;
  if (onlySelected && !entry_ids.length) { showMsg("Marca al menos una partida.", "error"); return; }
  try {
    await api("/api/saves/backup", "POST", { entry_ids, force: document.getElementById("saveForce").checked });
  } catch (e) { showMsg(e.message, "error"); }
}
async function backupProfiles() {
  try { await api("/api/profiles/backup", "POST", {}); }
  catch (e) { showMsg(e.message, "error"); }
}

async function loadAudit() {
  const a = await api("/api/audit");
  const box = document.getElementById("auditBox");
  if (!a.available) { box.textContent = "Aún no hay caché metadata.db. Conecta tu PS5 una vez primero."; return; }
  const total = Math.max(1, a.total_bytes);
  const cats = [
    ["Juegos y Apps", a.categories.apps.bytes, "#2f81f7"],
    ["Partidas Guardadas", a.categories.saves.bytes, "#2ea043"],
    [`Galería (${a.media_summary.photos_count} fotos, ${a.media_summary.videos_count} videos)`, a.categories.media.bytes, "#00b4d8"],
    ["Perfiles y Datos", a.categories.profiles.bytes, "#d29922"],
  ];
  box.innerHTML = `
    <div style="margin-bottom:14px;color:var(--muted)">Total indexado: <strong style="color:var(--text)">${fmtSize(a.total_bytes)}</strong></div>
    ${cats.map(([label, bytes, color]) => {
      const pct = (bytes / total * 100).toFixed(1);
      return `<div class="bar-row"><div class="top"><span>${esc(label)}</span><span>${fmtSize(bytes)} (${pct}%)</span></div>
        <div class="progress-track"><div class="progress-fill" style="width:${pct}%;background:${color}"></div></div></div>`;
    }).join("")}
    <h3 style="margin:18px 0 8px;font-size:14px">Partidas por usuario</h3>
    <table><thead><tr><th>Usuario</th><th>PS5</th><th>PS4</th><th>Tamaño</th></tr></thead><tbody>
      ${a.saves_by_user.map(u => `<tr><td>${esc(u.user_name)} [${esc(u.user_id_hex)}]</td><td>${u.ps5_saves}</td><td>${u.ps4_saves}</td><td>${fmtSize(u.bytes)}</td></tr>`).join("")}
    </tbody></table>
    <h3 style="margin:18px 0 8px;font-size:14px">Top juegos/apps que más ocupan</h3>
    <table><thead><tr><th>TitleID</th><th>Nombre</th><th>Tamaño</th></tr></thead><tbody>
      ${a.top_apps.map(x => `<tr><td><code>${esc(x.title_id)}</code></td><td>${esc(x.name)}</td><td>${fmtSize(x.bytes)}</td></tr>`).join("")}
    </tbody></table>
  `;
}

function setRestoreStatus(text, kind = "info") {
  const el = document.getElementById("restoreStatus");
  if (!el) return;
  if (!text) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  el.textContent = text;
  el.className = "banner" + (kind === "error" ? " error" : kind === "ok" ? " ok" : "");
}

function renderVerifyBadge(v, pending = false) {
  if (!v) {
    return `<span style="color:var(--muted)">${pending ? "En cola..." : "Sin verificar"}</span>`;
  }
  const errTip = v.errors && v.errors.length ? ` title="${esc(v.errors.join(' | '))}"` : "";
  return v.ok ? `<span class="badge b-ok">OK</span>` : `<span class="badge b-err"${errTip}>ERROR</span>`;
}

async function loadRestore(notify = false) {
  const btn = document.getElementById("btnRefreshRestore");
  if (notify && btn) {
    btn.disabled = true;
    btn.textContent = "Actualizando...";
  }
  try {
    const hist = document.getElementById("restoreHist").checked ? "1" : "0";
    const r = await api(`/api/restore/overview?history=${hist}`);
    const sSel = document.getElementById("restoreSnap");
    const prevSnap = sSel.value;
    sSel.innerHTML = r.snapshots.map(s => `<option value="${esc(s.console_id)}">${esc(s.console_id)} (${s.users_count} usuarios)</option>`).join("") ||
      `<option value="">Sin snapshot de consola</option>`;
    if (prevSnap && [...sSel.options].some(o => o.value === prevSnap)) sSel.value = prevSnap;

    document.getElementById("restoreBody").innerHTML = r.backups.map(b => {
      const v = verifyMap[b.key];
      return `<tr>
        <td><input type="checkbox" class="rchk" value="${esc(b.key)}" onchange="updateRestoreBtn()"></td>
        <td>${esc(b.platform)}</td><td><code>${esc(b.title_id)}</code></td>
        <td>${esc(b.game_name)}</td><td>${esc(b.user_name)}</td>
        <td>${esc(b.version_label)}</td><td>${fmtSize(b.size)}</td><td class="vcell">${renderVerifyBadge(v)}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="8" style="color:var(--muted)">No hay copias respaldadas todavía en ${esc(r.backup_dir)}.</td></tr>`;
    updateRestoreBtn();
    if (notify) {
      setRestoreStatus(`Lista actualizada: ${r.backups.length} respaldo(s) encontrado(s) en ${r.backup_dir}.`, "ok");
    }
  } catch (e) {
    setRestoreStatus(`Error al cargar respaldos: ${e.message}`, "error");
    showMsg(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Actualizar";
    }
  }
}

function updateRestoreBtn() {
  const btn = document.getElementById("btnStartRestore");
  if (!btn) return;
  const typed = document.getElementById("restoreConfirm").value.trim() === "RESTAURAR";
  const picked = document.querySelectorAll(".rchk:checked").length > 0;
  btn.disabled = !(typed && picked && appState && !appState.connected && !appState.task.busy);
}

async function verifyBackups() {
  const btn = document.getElementById("btnVerifyRestore");
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Iniciando...";
    }
    verifyMap = {};
    const cellByKey = new Map();
    document.querySelectorAll("#restoreBody tr").forEach(tr => {
      const chk = tr.querySelector(".rchk");
      const cell = tr.querySelector(".vcell");
      if (chk && cell) {
        cellByKey.set(chk.value, cell);
        cell.innerHTML = renderVerifyBadge(null, true);
      }
    });

    setRestoreStatus("Iniciando verificación SHA-256...", "info");
    const hist = document.getElementById("restoreHist").checked;
    await api("/api/restore/verify", "POST", { include_history: hist });

    let since = 0;
    while (true) {
      await new Promise(r => setTimeout(r, 300));
      const st = await api(`/api/restore/verify?since=${since}`);
      const batch = st.results || [];
      batch.forEach(x => {
        verifyMap[x.key] = x;
        const cell = cellByKey.get(x.key);
        if (cell) cell.innerHTML = renderVerifyBadge(x);
      });
      since = st.next_index ?? (since + batch.length);

      const pct = st.total ? Math.round((st.done / st.total) * 100) : 0;
      if (st.running) {
        if (btn) btn.textContent = st.total ? `Verificando ${st.done}/${st.total} (${pct}%)...` : "Buscando respaldos...";
        setRestoreStatus(
          st.total
            ? `Verificando SHA-256: ${st.done}/${st.total} (${pct}%) — ${st.current || "..."}`
            : (st.current || "Buscando respaldos..."),
          "info"
        );
        continue;
      }
      if (st.error) throw new Error(st.error);

      const msg = `Verificación SHA-256 completada: ${st.ok_count}/${st.total} respaldos íntegros.`;
      const kind = st.ok_count === st.total ? "ok" : "error";
      setRestoreStatus(msg, kind);
      showMsg(msg, kind);
      if (cellByKey.size !== st.total) await loadRestore(false);
      break;
    }
  } catch (e) {
    setRestoreStatus(`Error verificando integridad: ${e.message}`, "error");
    showMsg(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Verificar integridad SHA-256 (Offline)";
    }
  }
}

async function startRestore() {
  const keys = [...document.querySelectorAll(".rchk:checked")].map(x => x.value);
  try {
    await api("/api/restore/start", "POST", {
      keys,
      console_id: document.getElementById("restoreSnap").value,
      include_history: document.getElementById("restoreHist").checked,
      display_name: document.getElementById("restoreName").value,
      confirm: document.getElementById("restoreConfirm").value,
    });
    document.getElementById("restoreConfirm").value = "";
  } catch (e) { showMsg(e.message, "error"); }
}
async function stopRestore() {
  try { await api("/api/restore/stop", "POST", {}); }
  catch (e) { showMsg(e.message, "error"); }
}

async function saveSettings() {
  try {
    await api("/api/settings", "POST", {
      output_dir: document.getElementById("setOutDir").value,
      backup_dir: document.getElementById("setBakDir").value,
      keep_history: Number(document.getElementById("setHistory").value),
      use_remote_oracle: document.getElementById("setOracleMode").value === "remote",
      server_url: document.getElementById("setServerUrl").value,
      worker_key: document.getElementById("setWorkerKey").value,
      oracle_host: document.getElementById("setOracleHost").value,
      oracle_port: Number(document.getElementById("setOraclePort").value),
    });
    document.getElementById("setWorkerKey").value = "";
    showMsg("Ajustes guardados.", "ok");
  } catch (e) { showMsg(e.message, "error"); }
}
async function importExternal(idx) {
  const cfg = (appState?.external_configs || [])[idx];
  if (!cfg) return;
  try { await api("/api/settings/import", "POST", { path: cfg.path }); settingsLoaded = false; showMsg("Credenciales importadas.", "ok"); }
  catch (e) { showMsg(e.message, "error"); }
}
async function startDeviceAuth() {
  try { await api("/api/settings/device-auth", "POST", { server_url: document.getElementById("setServerUrl").value }); }
  catch (e) { showMsg(e.message, "error"); }
}

async function shutdownApp() {
  if (appState?.task?.busy) {
    if (!confirm("Hay una tarea en curso. ¿Seguro que quieres cerrar PS5 DirectLAN?")) return;
  }
  appClosed = true;
  try { await api("/api/shutdown", "POST", {}); } catch (e) {}
  document.body.innerHTML = `
    <div style="max-width:520px;margin:18vh auto;padding:24px;text-align:center;font-family:'Segoe UI',sans-serif;color:#e6edf7">
      <h2>PS5 DirectLAN cerrada limpiamente</h2>
      <p style="color:#93a4bd">Si había una sesión activa, se envió DisconnectPS5 (0x94). Ya puedes cerrar esta pestaña.</p>
    </div>`;
  try { window.close(); } catch (e) {}
}

window.addEventListener("pagehide", () => {
  if (appClosed) return;
  try {
    fetch("/api/client-closed", {
      method: "POST",
      headers: { "X-PS5-Token": SESSION_TOKEN, "Content-Type": "application/json" },
      body: "{}",
      keepalive: true,
    });
  } catch (e) {}
});

async function loadGarlicStatus(force=false) {
  try {
    const g = await api(`/api/garlic/status?force=${force ? "1" : "0"}`);
    renderGarlicStatus(g);
  } catch (e) {
    const pill = document.getElementById("garlicPill");
    if (pill) { pill.textContent = "GarlicSaves: sin conexión"; pill.className = "pill warn"; }
  }
}

function renderGarlicStatus(g) {
  const pill = document.getElementById("garlicPill");
  const acc = g.account || {};
  const st = g.stats || {};
  const mem = acc.membership || {};

  if (!g.use_remote_oracle) {
    pill.textContent = "Oráculo Local LAN";
    pill.className = "pill ok";
  } else if (acc.state === "ok" && acc.priorityActive) {
    const left = mem.daysLeft != null ? ` (${mem.daysLeft}d)` : "";
    pill.textContent = `GarlicSaves: ${acc.username} · Priority${left}`;
    pill.className = "pill ok";
  } else if (acc.state === "ok") {
    pill.textContent = `GarlicSaves: ${acc.username} · Free`;
    pill.className = "pill";
  } else if (acc.state === "rejected") {
    pill.textContent = "GarlicSaves: Clave rechazada";
    pill.className = "pill danger";
  } else if (acc.state === "unauthorized") {
    pill.textContent = "GarlicSaves: Sin iniciar sesión";
    pill.className = "pill warn";
  } else {
    pill.textContent = "GarlicSaves: No disponible";
    pill.className = "pill warn";
  }

  const logoutBtn = document.getElementById("btnGarlicLogout");
  if (logoutBtn) logoutBtn.classList.toggle("hidden", acc.state === "unauthorized");

  const accGrid = document.getElementById("garlicAccountGrid");
  if (accGrid) {
    let estadoTxt = "Sin vincular", estadoCol = "#f2cc60";
    if (acc.state === "ok") {
      estadoTxt = acc.priorityActive ? "Priority Activo" : (mem.state === "expired" ? "Priority Expirado (Free)" : "Capa Gratuita (Free)");
      estadoCol = acc.priorityActive ? "#7ee787" : "#79c0ff";
    } else if (acc.state === "rejected") {
      estadoTxt = "Credencial rechazada"; estadoCol = "#ff7b72";
    } else if (acc.state === "unavailable") {
      estadoTxt = "Sin conexión"; estadoCol = "#f2cc60";
    }

    const expTxt = mem.expiresAt ? new Date(mem.expiresAt).toLocaleString() : "—";
    let tiempoTxt = "—";
    if (mem.daysLeft != null && mem.daysLeft > 1) tiempoTxt = `${mem.daysLeft} días`;
    else if (mem.hoursLeft != null) tiempoTxt = `${mem.hoursLeft} horas`;
    if (mem.allowance) tiempoTxt = `${mem.allowance.remaining}/${mem.allowance.limit} trabajos`;

    accGrid.innerHTML = `
      <div class="stat"><div class="label">Usuario</div><div class="val">${esc(acc.username || "—")}</div></div>
      <div class="stat"><div class="label">Estado</div><div class="val" style="color:${estadoCol}">${esc(estadoTxt)}</div></div>
      <div class="stat"><div class="label">Plan</div><div class="val">${esc(mem.planLabel || "—")}</div></div>
      <div class="stat"><div class="label">Tiempo / Cupo restante</div><div class="val">${esc(tiempoTxt)}</div></div>
      <div class="stat"><div class="label">Vencimiento</div><div class="val" style="font-size:14px">${esc(expTxt)}</div></div>
      <div class="stat"><div class="label">Renovación automática</div><div class="val">${mem.autoRenew === true ? "Sí" : (mem.autoRenew === false ? "No" : "—")}</div></div>
    `;
  }

  const linksRow = document.getElementById("garlicLinksRow");
  if (linksRow && g.pages) {
    linksRow.innerHTML = `
      <a class="btn sec" href="${esc(g.pages.manage)}" target="_blank">Gestionar cuenta en GarlicSaves</a>
      <a class="btn sec" href="${esc(g.pages.get)}" target="_blank">Planes Priority Queue</a>
    `;
  }

  const hPill = document.getElementById("garlicHealthPill");
  const qWarn = document.getElementById("garlicQueueWarn");
  const qGrid = document.getElementById("garlicQueueGrid");
  const opsBody = document.getElementById("garlicOpsBody");

  if (st.state !== "ok") {
    if (hPill) { hPill.textContent = "Sin datos"; hPill.className = "pill warn"; }
    if (qGrid) qGrid.innerHTML = `<div class="stat"><div class="label">Error</div><div class="val" style="font-size:14px">${esc(st.error || "No disponible")}</div></div>`;
    return;
  }

  if (hPill) {
    const map = { ok: ["Operativo", "pill ok"], busy: ["Ocupado", "pill warn"], down: ["Sin workers", "pill danger"] };
    const [txt, cls] = map[st.level] || ["Operativo", "pill"];
    hPill.textContent = `${txt} · ${st.workersOnline} worker(s)`;
    hPill.className = cls;
  }

  if (qWarn) {
    if (st.freeQueueSuspended) {
      qWarn.textContent = "La cola gratuita está cerrada temporalmente. Priority Queue opera con normalidad.";
      qWarn.classList.remove("hidden");
    } else if (st.freeQueueCooldown || st.freeQueueReopenIn > 0) {
      qWarn.textContent = `Cola gratuita en cooldown (reabre en ~${st.freeQueueReopenIn}s). Priority Queue disponible.`;
      qWarn.classList.remove("hidden");
    } else {
      qWarn.classList.add("hidden");
    }
  }

  if (qGrid) {
    const freeCap = st.freeQueueLimit ? `${st.freeQueued}/${st.freeQueueLimit}` : String(st.freeQueued ?? 0);
    qGrid.innerHTML = `
      <div class="stat"><div class="label">Workers online</div><div class="val" style="color:#7ee787">${st.workersOnline}</div></div>
      <div class="stat"><div class="label">Cola Priority (en espera / activos)</div><div class="val">${st.priorityQueued} / ${st.priorityRunning ?? 0}</div></div>
      <div class="stat"><div class="label">Cola Gratis (espera / activos)</div><div class="val">${esc(freeCap)} / ${st.freeRunning ?? 0}</div></div>
      <div class="stat"><div class="label">Tasa de éxito global</div><div class="val">${esc(st.successRate || "—")}</div></div>
    `;
  }

  if (opsBody) {
    opsBody.innerHTML = (st.operations || []).map(o => `
      <tr><td><code>${esc(o.operation)}</code></td><td>${o.done}</td><td>${o.failed}</td><td>${o.total}</td><td>${esc(o.rate || "—")}</td></tr>
    `).join("") || `<tr><td colspan="5" style="color:var(--muted)">Sin desglose de operaciones.</td></tr>`;
  }
}

async function logoutGarlic() {
  if (!confirm("¿Desvincular tu cuenta de GarlicSaves de este equipo?")) return;
  try {
    await api("/api/garlic/logout", "POST", {});
    showMsg("Cuenta de GarlicSaves desvinculada.", "ok");
    loadGarlicStatus(true);
  } catch (e) { showMsg(e.message, "error"); }
}

async function loadLab() {
  try {
    labCache = await api("/api/lab/overview");
    renderLab();
  } catch (e) { showMsg(e.message, "error"); }
}

function _fillAccountSelect(selId, users) {
  const sel = document.getElementById(selId);
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = users.map(u =>
    `<option value="${esc(u.user_id_hex)}|${esc(u.account_id_hex)}|${esc(u.user_name)}">${esc(u.user_name)} [${esc(u.user_id_hex)}] (${esc(u.account_id_hex)})</option>`
  ).join("") + `<option value="MANUAL">Otro Account ID manual (16-hex)...</option>`;
  if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
}

function toggleManualAcc(selId, inputId) {
  const isManual = document.getElementById(selId).value === "MANUAL";
  document.getElementById(inputId).classList.toggle("hidden", !isManual);
}

function _readTargetAccount(selId, inputId) {
  const val = document.getElementById(selId).value;
  if (val === "MANUAL") {
    const acc = document.getElementById(inputId).value.trim();
    if (!/^[0-9a-fA-F]{16}$/.test(acc)) throw new Error("Introduce un Account ID válido de 16 dígitos hexadecimales.");
    return { target_user_hex: "", target_user_name: "", account_id_hex: acc };
  }
  const [uid, acc, uname] = val.split("|");
  return { target_user_hex: uid, target_user_name: uname, account_id_hex: acc };
}

function renderLab() {
  if (!labCache) return;
  const bSel = document.getElementById("labBackupSel");
  const prevB = bSel.value;
  bSel.innerHTML = (labCache.backups || []).map(b =>
    `<option value="${esc(b.key)}">[${esc(b.platform)}] ${esc(b.game_name)} (${esc(b.title_id)}) — ${esc(b.user_name)} · ${fmtSize(b.size)}</option>`
  ).join("") || `<option value="">No hay respaldos en Backups_PS5/</option>`;
  if (prevB && [...bSel.options].some(o => o.value === prevB)) bSel.value = prevB;
  onLabBackupChange();

  _fillAccountSelect("labResignUser", labCache.users || []);
  _fillAccountSelect("labEncUser", labCache.users || []);
  toggleManualAcc("labResignUser", "labResignManual");
  toggleManualAcc("labEncUser", "labEncManual");

  const body = document.getElementById("labWsBody");
  body.innerHTML = (labCache.workspaces || []).map((w, idx) => `
    <tr>
      <td>${esc(w.platform)}</td>
      <td><code>${esc(w.title_id)}</code></td>
      <td>${esc(w.game_name)}</td>
      <td><code>${esc(w.slot_name)}</code></td>
      <td>${esc(w.user_name)}</td>
      <td>${esc(w.decrypted_at)}</td>
      <td class="row">
        <button class="btn sec" style="padding:5px 9px;font-size:12px" onclick="openLabFolder(${idx})">Abrir carpeta</button>
        <button class="btn ok" style="padding:5px 9px;font-size:12px" ${appState?.task?.busy?'disabled':''} onclick="labEncrypt(${idx})">Recifrar</button>
      </td>
    </tr>
  `).join("") || `<tr><td colspan="7" style="color:var(--muted)">Aún no has descifrado ninguna partida. Elige un respaldo arriba y pulsa "Descifrar a _Lab/".</td></tr>`;
}

function onLabBackupChange() {
  const bKey = document.getElementById("labBackupSel").value;
  const b = (labCache?.backups || []).find(x => x.key === bKey);
  const sSel = document.getElementById("labSlotSel");
  if (!b) { sSel.innerHTML = `<option value="">—</option>`; return; }
  sSel.innerHTML = `<option value="">Todos los slots (${b.slots.length})</option>` +
    b.slots.map(s => `<option value="${esc(s.slot_name)}">${esc(s.slot_name)} (${fmtSize(s.size)})</option>`).join("");
}

async function openLabFolder(idx) {
  const ws = (labCache?.workspaces || [])[idx];
  if (!ws) return;
  try { await api("/api/open-folder", "POST", { path: ws.files_dir }); }
  catch (e) { showMsg(e.message, "error"); }
}

async function labDecrypt() {
  const backup_key = document.getElementById("labBackupSel").value;
  if (!backup_key) { showMsg("No hay ningún respaldo seleccionado.", "error"); return; }
  try {
    await api("/api/lab/decrypt", "POST", {
      backup_key,
      slot_name: document.getElementById("labSlotSel").value,
    });
  } catch (e) { showMsg(e.message, "error"); }
}

async function labEncrypt(idx) {
  const ws = (labCache?.workspaces || [])[idx];
  if (!ws) return;
  try {
    const target = _readTargetAccount("labEncUser", "labEncManual");
    if (target.target_user_hex && ws.user_id_hex && target.target_user_hex !== ws.user_id_hex) {
      if (!confirm(`Esta partida era de ${ws.user_name}, pero elegiste cifrarla para ${target.target_user_name}. ¿Continuar?`)) {
        return;
      }
    }
    const apply = document.getElementById("labApplyBackup").checked && Boolean(target.target_user_hex);
    await api("/api/lab/encrypt", "POST", {
      workspace_key: ws.key,
      ...target,
      apply_to_backup: apply,
    });
  } catch (e) { showMsg(e.message, "error"); }
}

async function labResign() {
  const backup_key = document.getElementById("labBackupSel").value;
  if (!backup_key) { showMsg("No hay ningún respaldo seleccionado.", "error"); return; }
  try {
    const target = _readTargetAccount("labResignUser", "labResignManual");
    await api("/api/lab/resign", "POST", { backup_key, ...target });
  } catch (e) { showMsg(e.message, "error"); }
}

async function cancelLabJob() {
  try { await api("/api/lab/cancel", "POST", {}); }
  catch (e) { showMsg(e.message, "error"); }
}

async function browseInto(inputId, title) {
  const inp = document.getElementById(inputId);
  if (!inp) return;
  try {
    const res = await api("/api/browse-folder", "POST", { initial_dir: inp.value, title });
    if (res.path) inp.value = res.path;
  } catch (e) { showMsg(e.message, "error"); }
}

async function finishOnboarding() {
  try {
    await api("/api/settings", "POST", {
      output_dir: document.getElementById("onbOutDir").value,
      backup_dir: document.getElementById("onbBakDir").value,
    });
    settingsLoaded = false;
    showMsg("Configuración inicial guardada.", "ok");
  } catch (e) { showMsg(e.message, "error"); }
}

async function openConfiguredDir(kind) {
  const path = kind === "media" ? appState?.settings?.output_dir : appState?.settings?.backup_dir;
  if (!path) return;
  try { await api("/api/open-folder", "POST", { path }); }
  catch (e) { showMsg(e.message, "error"); }
}

async function loadJxrOverview() {
  const fmt = document.getElementById("jxrFmtSel")?.value || "png";
  try {
    const d = await api(`/api/media/jxr?fmt=${encodeURIComponent(fmt)}`);
    const pill = document.getElementById("jxrSummaryPill");
    if (pill) {
      pill.textContent = `${d.total_jxr} fotos .jxr · ${d.already_converted} convertidas · ${d.pending} pendientes`;
      pill.className = d.pending > 0 ? "pill warn" : "pill ok";
    }
    const sel = document.getElementById("jxrGameSel");
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = `<option value="">Todos los juegos (${d.pending} pendientes)</option>` +
        (d.games || []).map(g => `<option value="${esc(g.game)}">${esc(g.game)} (${g.pending}/${g.total} pendientes)</option>`).join("");
      if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
    }
  } catch (e) { /* silencioso si aún no existe la carpeta */ }
}

async function startJxrConvert() {
  try {
    await api("/api/media/convert-jxr", "POST", {
      fmt: document.getElementById("jxrFmtSel").value,
      game: document.getElementById("jxrGameSel").value,
      overwrite: document.getElementById("jxrOverwrite").checked,
    });
  } catch (e) { showMsg(e.message, "error"); }
}


pollState();
loadGarlicStatus(false);
