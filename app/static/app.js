/* GeoSync Review Studio */
const state = {
  status: null,
  scan: null,
  selected: new Set(),
  overrides: new Map(), // id -> {lat, lon, source, confidence}
  activeId: null,
  filter: "all",
};

// Leaflet Map Setup
const map = L.map("map", { zoomControl: true }).setView([37.7749, -122.4194], 10);
let currentTileLayer = null;
let tileUrls = {
  voyager: "https://basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}@2x.png",
  dark: "https://basemaps.cartocdn.com/dark_all/{z}/{x}/{y}@2x.png",
};
let activeTileStyle = "voyager";

function setMapStyle(styleName) {
  activeTileStyle = styleName;
  if (currentTileLayer) map.removeLayer(currentTileLayer);
  currentTileLayer = L.tileLayer(tileUrls[styleName] || tileUrls.voyager, {
    attribution: "&copy; OpenStreetMap &copy; CARTO",
    maxZoom: 20,
    tileSize: 256,
  }).addTo(map);
  document.getElementById("btn-tile-voyager")?.classList.toggle("active", styleName === "voyager");
  document.getElementById("btn-tile-dark")?.classList.toggle("active", styleName === "dark");
}
setMapStyle("voyager");

const trackLayer = L.layerGroup().addTo(map);
const anchorLayer = L.layerGroup().addTo(map);
const proposalLayer = L.layerGroup().addTo(map);
const focusLayer = L.layerGroup().addTo(map);
const proposalMarkers = new Map();

function showToast(msg, durationMs = 3500) {
  const el = document.getElementById("map-toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), durationMs);
}

function fmtLocal(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString([], {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

function effectiveCoord(p) {
  if (state.overrides.has(p.id)) return state.overrides.get(p.id);
  return {
    lat: p.match.lat,
    lon: p.match.lon,
    source: p.match.source,
    confidence: p.match.confidence,
  };
}

function colorForConf(conf) {
  if (conf === "high") return "#10b981";
  if (conf === "medium") return "#eab308";
  if (conf === "manual") return "#38bdf8";
  return "#f43f5e";
}

async function fetchJSON(url, opts = {}) {
  const r = await fetch(url, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || data.error || `HTTP ${r.status}`);
  return data;
}

async function refreshStatus() {
  try {
    const s = await fetchJSON("/api/status");
    const firstLoad = !state.status;
    state.status = s;
    if (s.map_tiles) {
      const changed = s.map_tiles.voyager !== tileUrls.voyager || s.map_tiles.dark !== tileUrls.dark;
      tileUrls = { voyager: s.map_tiles.voyager, dark: s.map_tiles.dark };
      if (firstLoad || changed) setMapStyle(activeTileStyle);
    }

    const tPill = document.getElementById("tracker-pill");
    const tText = document.getElementById("tracker-text");
    if (s.tracker.reachable) {
      tPill.className = "pill pill-ok";
      const ws = s.tracker.ws_connected ? "Live WS" : "Polling";
      tText.textContent = `NAS GPS: ${s.tracker.total_points.toLocaleString()} pts (${ws})`;
    } else {
      tPill.className = "pill pill-err";
      tText.textContent = "NAS GPS: Offline";
    }

    const pPill = document.getElementById("photos-pill");
    const pText = document.getElementById("photos-text");
    const btnAuth = document.getElementById("btn-auth");
    if (s.photos_bridge.authorized) {
      pPill.className = "pill pill-ok";
      pText.textContent = `Photos API: ${s.photos_bridge.authorization}`;
      btnAuth.classList.add("hidden");
    } else {
      pPill.className = "pill pill-warn";
      pText.textContent = `Photos API: ${s.photos_bridge.authorization}`;
      btnAuth.classList.remove("hidden");
    }

    renderRollbacks(s.rollbacks || []);
  } catch (err) {
    showToast(`Status check failed: ${err.message}`, 5000);
  }
}

async function previewTrackOnly() {
  const days = document.getElementById("range-days").value;
  document.getElementById("btn-gpx").href = `/api/export.gpx?days=${days}`;
  try {
    const res = await fetchJSON(`/api/track?days=${days}`);
    renderTrackOnMap(
      res.points.map((p) => ({
        lat: p.lat,
        lon: p.lon,
        timestamp_utc: p.timestamp_utc,
        kind: "ha_gps",
        label: p.entity_id,
        accuracy_m: p.accuracy_m,
      }))
    );
    showToast(`Loaded ${res.count} archived GPS points from ${res.source}`);
  } catch (err) {
    showToast(`Track preview error: ${err.message}`, 5000);
  }
}

function renderTrackOnMap(trackPoints) {
  trackLayer.clearLayers();
  anchorLayer.clearLayers();
  if (!trackPoints || !trackPoints.length) return;

  const latlngs = [];
  for (const pt of trackPoints) {
    latlngs.push([pt.lat, pt.lon]);
    const isIphone = pt.kind === "iphone_photo";
    const marker = L.circleMarker([pt.lat, pt.lon], {
      radius: isIphone ? 6 : 3.5,
      color: isIphone ? "#f59e0b" : "#38bdf8",
      fillColor: isIphone ? "#fbbf24" : "#38bdf8",
      fillOpacity: isIphone ? 0.9 : 0.6,
      weight: isIphone ? 2 : 1,
    });
    marker.bindTooltip(
      `<strong>${isIphone ? "iPhone Photo" : "HA GPS"}</strong><br>${fmtLocal(pt.timestamp_utc)}<br>${pt.label}${
        pt.accuracy_m != null ? ` (±${Math.round(pt.accuracy_m)}m)` : ""
      }`
    );
    marker.addTo(anchorLayer);
  }
  L.polyline(latlngs, { color: "#38bdf8", weight: 2.5, opacity: 0.55 }).addTo(trackLayer);
  map.fitBounds(L.latLngBounds(latlngs).pad(0.12));
}

function renderProposalsOnMap() {
  proposalLayer.clearLayers();
  proposalMarkers.clear();
  if (!state.scan) return;

  for (const p of state.scan.proposals) {
    const coord = effectiveCoord(p);
    if (coord.lat == null || coord.lon == null) continue;
    const color = colorForConf(coord.confidence);
    const icon = L.divIcon({
      className: "geosync-pin",
      html: `<div style="width:14px;height:14px;border-radius:50%;background:${color};border:2px solid #0b0e12;box-shadow:0 0 0 2px ${
        state.selected.has(p.id) ? "#fff" : "transparent"
      };"></div>`,
      iconSize: [14, 14],
      iconAnchor: [7, 7],
    });

    const m = L.marker([coord.lat, coord.lon], { icon, draggable: true });
    m.bindTooltip(`<strong>${p.filename}</strong><br>${p.camera}<br>${fmtLocal(p.creation_date)}<br>${coord.confidence} (${coord.source})`);
    m.on("click", () => focusProposal(p.id, true));
    m.on("dragend", (ev) => {
      const ll = ev.target.getLatLng();
      state.overrides.set(p.id, {
        lat: Number(ll.lat.toFixed(7)),
        lon: Number(ll.lng.toFixed(7)),
        source: "manual_pin",
        confidence: "manual",
      });
      state.selected.add(p.id);
      renderProposalsList();
      renderProposalsOnMap();
      updateActionBar();
      showToast(`Pinned ${p.filename} manually at ${ll.lat.toFixed(5)}, ${ll.lng.toFixed(5)}`);
    });
    m.addTo(proposalLayer);
    proposalMarkers.set(p.id, m);
  }
}

function focusProposal(id, scrollCard = false) {
  state.activeId = id;
  focusLayer.clearLayers();
  const p = state.scan?.proposals.find((x) => x.id === id);
  if (!p) return;

  const coord = effectiveCoord(p);
  if (coord.lat != null && coord.lon != null) {
    map.setView([coord.lat, coord.lon], Math.max(map.getZoom(), 15), { animate: true });
    L.circleMarker([coord.lat, coord.lon], {
      radius: 13, color: "#fff", weight: 2, fillOpacity: 0,
    }).addTo(focusLayer);

    // Draw dashed lines to before/after bracketing anchors
    for (const end of [p.match.before, p.match.after]) {
      if (end && end.lat != null) {
        L.polyline([[coord.lat, coord.lon], [end.lat, end.lon]], {
          color: "#f59e0b", weight: 1.5, dashArray: "4 4", opacity: 0.75,
        }).addTo(focusLayer);
      }
    }
  }

  document.querySelectorAll(".photo-card").forEach((el) => {
    el.classList.toggle("active", el.dataset.id === id);
  });
  if (scrollCard) {
    const card = document.querySelector(`.photo-card[data-id="${CSS.escape(id)}"]`);
    if (card) card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

function renderScanResult(scan) {
  state.scan = scan;
  state.selected.clear();
  state.overrides.clear();

  // Auto-select ONLY High confidence matches
  for (const p of scan.proposals) {
    if (p.match.auto_approve && p.match.lat != null) {
      state.selected.add(p.id);
    }
  }

  const s = scan.summary;
  document.getElementById("st-scanned").textContent = s.total_scanned;
  document.getElementById("st-anchors").textContent = `${s.iphone_anchors + s.ha_anchors}`;
  document.getElementById("st-high").textContent = s.high_confidence;
  document.getElementById("st-med").textContent = s.medium_confidence;
  document.getElementById("st-low").textContent = s.low_or_ambiguous + s.unmatched;
  document.getElementById("badge-proposals").textContent = scan.proposals.length;
  document.getElementById("badge-excluded").textContent = scan.excluded.length;

  const warnBox = document.getElementById("warnings-box");
  const allWarnings = [...(scan.warnings || [])];
  if (scan.scan_window?.track_warning) allWarnings.push(scan.scan_window.track_warning);
  if (allWarnings.length) {
    warnBox.innerHTML = allWarnings.map((w) => `<div>⚠ ${w}</div>`).join("");
    warnBox.classList.remove("hidden");
  } else {
    warnBox.classList.add("hidden");
  }

  renderTrackOnMap(scan.track);
  renderProposalsOnMap();
  renderProposalsList();
  renderExcludedList(scan.excluded);
  updateActionBar();
}

function renderProposalsList() {
  const list = document.getElementById("proposals-list");
  if (!state.scan || !state.scan.proposals.length) {
    list.innerHTML = `<div class="empty-state"><h3>All Clear</h3><p>No untagged camera photos found in this date range.</p></div>`;
    return;
  }

  const items = state.scan.proposals.filter((p) => {
    const c = effectiveCoord(p).confidence;
    if (state.filter === "high") return c === "high";
    if (state.filter === "medium") return c === "medium";
    if (state.filter === "low") return c === "low" || c === "none";
    if (state.filter === "selected") return state.selected.has(p.id);
    return true;
  });

  if (!items.length) {
    list.innerHTML = `<div class="empty-state"><p>No photos match this filter.</p></div>`;
    return;
  }

  list.innerHTML = "";
  for (const p of items) {
    const coord = effectiveCoord(p);
    const hasCoord = coord.lat != null && coord.lon != null;
    const card = document.createElement("div");
    card.className = `photo-card ${state.activeId === p.id ? "active" : ""}`;
    card.dataset.id = p.id;

    const thumbUrl = `/api/thumb?id=${encodeURIComponent(p.id)}&size=180`;
    card.innerHTML = `
      <input type="checkbox" ${state.selected.has(p.id) ? "checked" : ""} ${!hasCoord ? "disabled" : ""} />
      <div class="thumb-wrap"><img loading="lazy" src="${thumbUrl}" alt="" onerror="this.remove();this.parentNode.textContent='RAW';" /></div>
      <div class="card-body">
        <div class="card-top">
          <span class="filename" title="${p.filename}">${p.filename}</span>
          <span class="conf-tag conf-${coord.confidence}">${coord.confidence}</span>
        </div>
        <div class="meta-line">${p.camera}${p.lens ? " · " + p.lens : ""}</div>
        <div class="meta-line">${fmtLocal(p.creation_date)}${hasCoord ? ` · ${coord.lat.toFixed(4)}, ${coord.lon.toFixed(4)}` : ""}</div>
        <div class="reason-line">${coord.source === "manual_pin" ? "Manually placed on map" : p.match.reason}</div>
      </div>
    `;

    // Ambiguous quick-pick buttons
    if (p.match.status === "ambiguous" && (p.match.before || p.match.after)) {
      const picks = document.createElement("div");
      picks.className = "ambig-picks";
      if (p.match.before) {
        const b = document.createElement("button");
        b.className = "mini-btn";
        b.textContent = `Use Before (${Math.abs(p.match.before.delta_min).toFixed(0)}m prior)`;
        b.onclick = (e) => {
          e.stopPropagation();
          state.overrides.set(p.id, {
            lat: p.match.before.lat, lon: p.match.before.lon, source: "manual_before", confidence: "manual",
          });
          state.selected.add(p.id);
          renderProposalsList(); renderProposalsOnMap(); updateActionBar(); focusProposal(p.id);
        };
        picks.appendChild(b);
      }
      if (p.match.after) {
        const a = document.createElement("button");
        a.className = "mini-btn";
        a.textContent = `Use After (${Math.abs(p.match.after.delta_min).toFixed(0)}m later)`;
        a.onclick = (e) => {
          e.stopPropagation();
          state.overrides.set(p.id, {
            lat: p.match.after.lat, lon: p.match.after.lon, source: "manual_after", confidence: "manual",
          });
          state.selected.add(p.id);
          renderProposalsList(); renderProposalsOnMap(); updateActionBar(); focusProposal(p.id);
        };
        picks.appendChild(a);
      }
      card.querySelector(".card-body").appendChild(picks);
    }

    const cb = card.querySelector('input[type="checkbox"]');
    cb.addEventListener("click", (e) => {
      e.stopPropagation();
      if (cb.checked) state.selected.add(p.id);
      else state.selected.delete(p.id);
      renderProposalsOnMap();
      updateActionBar();
    });
    card.addEventListener("click", () => focusProposal(p.id));
    list.appendChild(card);
  }
}

function renderExcludedList(excluded) {
  const el = document.getElementById("excluded-list");
  if (!excluded || !excluded.length) {
    el.innerHTML = `<div class="empty-state"><p>No excluded items in this scan.</p></div>`;
    return;
  }
  el.innerHTML = excluded
    .map(
      (x) => `
      <div class="simple-row">
        <div>
          <div class="filename">${x.filename || x.id}</div>
          <div class="meta-line">${fmtLocal(x.creation_date)} · ${x.media_type}</div>
        </div>
        <span class="badge">${x.reason}</span>
      </div>`
    )
    .join("");
}

function renderRollbacks(batches) {
  document.getElementById("badge-rollbacks").textContent = batches.length;
  const el = document.getElementById("rollbacks-list");
  if (!batches.length) {
    el.innerHTML = `<div class="empty-state"><p>No batches applied yet.</p></div>`;
    return;
  }
  el.innerHTML = "";
  for (const b of batches) {
    const row = document.createElement("div");
    row.className = "simple-row";
    row.innerHTML = `
      <div>
        <div class="filename">${b.batch_id}</div>
        <div class="meta-line">${fmtLocal(b.created_at_utc)} · ${b.applied_count} applied, ${b.skipped_count} skipped</div>
        <div class="meta-line">${(b.sample_files || []).join(", ")}</div>
      </div>
      <button class="btn btn-rose">Revert</button>
    `;
    row.querySelector("button").onclick = () => confirmRollback(b.batch_id, b.applied_count);
    el.appendChild(row);
  }
}

function updateActionBar() {
  const n = state.selected.size;
  document.getElementById("selected-count").textContent = `${n} selected`;
  document.getElementById("btn-canary").disabled = n === 0;
  document.getElementById("btn-dryrun").disabled = n === 0;
  document.getElementById("btn-apply").disabled = n === 0;
}

function buildPayload(limit = null) {
  if (!state.scan) return [];
  const items = [];
  for (const p of state.scan.proposals) {
    if (!state.selected.has(p.id)) continue;
    const coord = effectiveCoord(p);
    if (coord.lat == null || coord.lon == null) continue;
    items.push({
      id: p.id,
      lat: coord.lat,
      lon: coord.lon,
      altitude: p.match.altitude,
      filename: p.filename,
      creation_date: p.creation_date,
      source: coord.source,
      confidence: coord.confidence,
    });
    if (limit && items.length >= limit) break;
  }
  return items;
}

function openModal(title, html, confirmLabel, onConfirm) {
  const bd = document.getElementById("modal-backdrop");
  document.getElementById("modal-title").textContent = title;
  document.getElementById("modal-body").innerHTML = html;
  const btn = document.getElementById("modal-confirm");
  btn.textContent = confirmLabel;
  btn.classList.toggle("hidden", !onConfirm);
  btn.onclick = async () => {
    btn.disabled = true;
    try {
      await onConfirm();
    } finally {
      btn.disabled = false;
      bd.classList.add("hidden");
    }
  };
  bd.classList.remove("hidden");
}

document.getElementById("modal-cancel").onclick = () => {
  document.getElementById("modal-backdrop").classList.add("hidden");
};

async function executeApply({ limit = null, dryRun = false }) {
  const items = buildPayload(limit);
  if (!items.length) return;
  const label = dryRun ? "Dry Run" : limit === 1 ? "Canary Apply (1 Photo)" : `Apply ${items.length} Locations`;
  const hasNasPhotos = Boolean(state.status?.tracker?.photos_dir_available);

  openModal(
    label,
    `<p>${
      dryRun
        ? "This will run every PhotoKit safety check (never-overwrite, read-only, screenshot check) without writing anything."
        : `About to write GPS coordinates to <strong>${items.length}</strong> untagged photo(s) via Apple's official <code>PHAssetChangeRequest.location</code> API.`
    }</p>
    <p style="margin-top:8px;">Hard guarantees: existing GPS is <strong>never</strong> overwritten, originals are untouched, and a rollback file is saved automatically.</p>
    ${
      hasNasPhotos
        ? `<label style="display:flex;align-items:center;gap:8px;margin-top:10px;padding:8px 10px;border-radius:8px;background:#0d1117;border:1px solid #2a313c;cursor:pointer;">
             <input id="chk-xmp-sidecar" type="checkbox" checked style="accent-color:#10b981;" />
             <span>Also write non-destructive <code>.xmp</code> sidecars in your NAS <code>icloudpd</code> archive for Immich (never modifies original JPG/HEIC bytes)</span>
           </label>`
        : ""
    }
    <pre>${items.slice(0, 8).map((x) => `${x.filename} -> (${x.lat.toFixed(5)}, ${x.lon.toFixed(5)}) [${x.confidence}]`).join("\n")}${
      items.length > 8 ? `\n… and ${items.length - 8} more` : ""
    }</pre>`,
    dryRun ? "Run Dry Run" : "Apply via PhotoKit",
    async () => {
      const writeXmp = Boolean(document.getElementById("chk-xmp-sidecar")?.checked);
      const res = await fetchJSON("/api/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items, batch_size: 25, dry_run: dryRun, write_xmp_sidecars: writeXmp }),
      });
      const xmpNote = res.sidecars
        ? ` · XMP sidecars: ${res.sidecars.written_count} written, ${res.sidecars.skipped_count} skipped`
        : "";
      showToast(
        `${dryRun ? "[Dry Run] " : ""}Applied: ${res.applied_count}, Skipped: ${res.skipped_count}${xmpNote}`,
        6500
      );
      await refreshStatus();
      if (!dryRun && res.applied_count > 0) {
        await doScan();
      }
    }
  );
}

function confirmRollback(batchId, count) {
  openModal(
    `Revert ${batchId}`,
    `<p>This will clear GPS back to <code>nil</code> for up to <strong>${count}</strong> photo(s) from this batch via PhotoKit.</p>
     <p style="margin-top:8px;">Safety guard: any photo whose pin you later edited manually (&gt;50m away) will be skipped automatically.</p>`,
    "Revert Batch",
    async () => {
      const res = await fetchJSON("/api/rollback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_id: batchId, dry_run: false }),
      });
      showToast(`Reverted ${res.reverted_count} photo(s), skipped ${res.skipped_count}`, 5000);
      await refreshStatus();
    }
  );
}

async function doScan() {
  const btn = document.getElementById("btn-scan");
  const days = Number(document.getElementById("range-days").value);
  document.getElementById("btn-gpx").href = `/api/export.gpx?days=${days}`;
  btn.disabled = true;
  btn.textContent = "Scanning Photos…";
  try {
    const res = await fetchJSON("/api/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ days }),
    });
    renderScanResult(res);
    showToast(`Scanned ${res.summary.total_scanned} assets · ${res.summary.eligible_untagged} untagged camera photos`);
  } catch (err) {
    showToast(err.message, 6000);
  } finally {
    btn.disabled = false;
    btn.textContent = "Scan & Match Photos";
  }
}

// Wire controls
document.getElementById("btn-auth").onclick = async () => {
  try {
    const r = await fetchJSON("/api/auth/prompt", { method: "POST" });
    showToast(r.message, 7000);
    // Poll auth status for 20s so UI flips green automatically when user clicks Allow
    let tries = 0;
    const iv = setInterval(async () => {
      tries++;
      await refreshStatus();
      if (state.status?.photos_bridge?.authorized || tries >= 15) clearInterval(iv);
    }, 1500);
  } catch (err) {
    showToast(err.message, 5000);
  }
};

document.getElementById("btn-preview-track").onclick = previewTrackOnly;
document.getElementById("btn-tile-voyager").onclick = () => setMapStyle("voyager");
document.getElementById("btn-tile-dark").onclick = () => setMapStyle("dark");
document.getElementById("btn-scan").onclick = doScan;
document.getElementById("btn-canary").onclick = () => executeApply({ limit: 1, dryRun: false });
document.getElementById("btn-dryrun").onclick = () => executeApply({ dryRun: true });
document.getElementById("btn-apply").onclick = () => executeApply({ dryRun: false });

document.getElementById("btn-sel-high").onclick = () => {
  if (!state.scan) return;
  state.selected.clear();
  for (const p of state.scan.proposals) {
    if (effectiveCoord(p).confidence === "high") state.selected.add(p.id);
  }
  renderProposalsList(); renderProposalsOnMap(); updateActionBar();
};
document.getElementById("btn-sel-none").onclick = () => {
  state.selected.clear();
  renderProposalsList(); renderProposalsOnMap(); updateActionBar();
};

document.querySelectorAll(".tab").forEach((t) => {
  t.onclick = () => {
    document.querySelectorAll(".tab").forEach((x) => x.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((x) => x.classList.remove("active"));
    t.classList.add("active");
    document.getElementById(`tab-${t.dataset.tab}`).classList.add("active");
  };
});

document.querySelectorAll(".fpill").forEach((fp) => {
  fp.onclick = () => {
    document.querySelectorAll(".fpill").forEach((x) => x.classList.remove("active"));
    fp.classList.add("active");
    state.filter = fp.dataset.filter;
    renderProposalsList();
  };
});

// Boot
(async () => {
  await refreshStatus();
  await previewTrackOnly();
})();
