const HAS_WEBCODECS = typeof window.VideoDecoder === "function" && typeof window.EncodedVideoChunk === "function";

const state = {
  section: "live", // "live" | "archive" | "snapshots"
  activeNvr: "all",
  data: null,
  run: null,
  liveRunning: true,
  liveTimer: null,
  liveGen: 0,
  liveBackoffUntil: new Map(),
  liveMuxAbort: null,
  liveDecoders: new Map(),
  liveRtspActiveKeys: new Set(),
  liveRtspFallbackKeys: new Set(),
  modalMuxAbort: null,
  modalDecoder: null,
  liveQuality: "sub",
  liveFilter: "all",
  liveSavedKeys: new Set(),
  snapFilter: "all",
  selectedDate: "",
  selectedSlot: "evening",
  cols: 3,
  activeCam: null,
  modalSlot: "live",
  recording: null,
  recordingByKey: {},
  recordingLoading: false,
  // Video Archive Playback (multi-camera grid + continuous 24h timeline + zero-freeze switching)
  archGridCols: 2, // 1 | 2 | 3 (2 = 2x2 grid of 4 cams, 3 = 3x3 up to 9 cams)
  archPage: 0,
  archListOpen: false,
  archZoomHours: 24, // 24 | 6 | 1
  archCamKey: "",
  archDate: "",
  archYear: new Date().getFullYear(),
  archMonth: new Date().getMonth() + 1,
  archDates: [],
  archGridData: null, // from /api/archive/grid-summary
  archSegments: [],
  archMergedBars: [],
  archShiftsByNvr: {},
  archActiveSeg: null,
  archCurrentSec: 0,
  archScale: 1,
  archPlaying: false,
  archPlayGen: 0,
  archAbortCtrl: null,
  archDecoders: new Map(),
  archSwitchTimer: null,
  archDemoTimer: null,
  archListAbort: null,
  archDatesAbort: null,
  archGridCache: new Map(),
  chatHistory: [],
  aiOpen: window.innerWidth >= 1260,
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const bar = $("toastBar");
  bar.textContent = msg;
  bar.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => bar.classList.add("hidden"), 4200);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok && !data.error) data.error = `HTTP ${res.status}`;
  return data;
}

function statusDotClass(status) {
  if (status === "ok") return "dot-ok";
  if (status === "warning") return "dot-warn";
  return "dot-off";
}

function statusLabel(status) {
  if (status === "ok") return "OK";
  if (status === "warning") return "ВНИМ";
  return "OFF";
}

function slotLabelRu(slot) {
  if (slot === "morning") return "Утро";
  if (slot === "evening") return "Вечер";
  return slot || "—";
}

function applyAiDrawerState() {
  $("workspace").classList.toggle("ai-open", state.aiOpen);
  $("btnToggleAi").classList.toggle("btn-primary", state.aiOpen);
  $("btnToggleAi").classList.toggle("btn-ghost", !state.aiOpen);
}

function switchSection(sec) {
  if (state.section === "archive" && sec !== "archive") {
    stopArchivePlayback(true);
  }
  state.section = sec;
  $("tabLive").classList.toggle("active", sec === "live");
  if ($("tabArchive")) $("tabArchive").classList.toggle("active", sec === "archive");
  $("tabSnaps").classList.toggle("active", sec === "snapshots");
  $("secLive").classList.toggle("hidden", sec !== "live");
  if ($("secArchive")) $("secArchive").classList.toggle("hidden", sec !== "archive");
  $("secSnapshots").classList.toggle("hidden", sec !== "snapshots");

  if (sec === "live") {
    renderLiveGrid();
    scheduleLiveTick(250);
  } else if (sec === "archive") {
    clearLiveTimer();
    openArchiveSection();
  } else {
    clearLiveTimer();
    renderSnapGrid();
  }
}

function renderTopbar() {
  const d = state.data;
  const run = state.run || {};
  const summ = run.summary || { total: 0, ok: 0, warning: 0, offline: 0 };
  const probs = (summ.warning ?? 0) + (summ.offline ?? 0);

  $("cntOk").textContent = summ.ok ?? 0;
  $("cntWarn").textContent = summ.warning ?? 0;
  $("cntOff").textContent = summ.offline ?? 0;

  $("liveAllCnt").textContent = summ.total ?? 0;
  $("liveProbCnt").textContent = probs;
  $("snapAllCnt").textContent = summ.total ?? 0;
  $("snapProbCnt").textContent = probs;

  $("demoBanner").classList.toggle("hidden", !d?.demo_mode);

  const disks = run.hdd || [];
  const hddChip = $("hddChip");
  if (!disks.length) {
    hddChip.innerHTML = `<span class="dot dot-warn"></span><span class="mono">Диск: —</span>`;
  } else {
    const allOk = disks.every((x) => x.healthy);
    hddChip.innerHTML = `<span class="dot ${allOk ? "dot-ok" : "dot-off"}"></span><span class="mono">Диск: ${allOk ? "OK" : "ERR"}</span>`;
  }

  const llm = d?.llm || {};
  const llmMode = llm.online ? (llm.provider === "openai" ? "API ONLINE" : "ONLINE") : "DIAG-TOOLS";
  $("chatSub").textContent = `${llm.online ? (llm.model || "LLM") : "Встроенная диагностика"} · ${llmMode}`;

  const sched = d?.schedule?.config || {};
  const tasks = d?.schedule?.tasks || {};
  const installed = Object.values(tasks).some((t) => t.installed);
  $("schedPill").textContent = `${sched.morning || "08:30"} / ${sched.evening || "20:30"}${installed ? " · ON" : ""}`;
}

function recInfoForKey(key) {
  return state.recordingByKey?.[key] || null;
}

function recBadgeSpec(info) {
  if (!info) return null;
  if (info.status === "recording") {
    return { cls: "rec-ok", dot: "dot-ok", text: "REC", title: info.note || "Запись в архив идёт" };
  }
  if (info.status === "idle") {
    const mins = info.minutes_ago;
    const age = mins == null ? "" : mins < 120 ? ` ${mins}м` : ` ${Math.round(mins / 60)}ч`;
    return { cls: "rec-idle", dot: "dot-warn", text: `АРХ${age}`, title: info.note || "Последняя запись давно" };
  }
  if (info.status === "not_recording") {
    return { cls: "rec-no", dot: "dot-off", text: "НЕТ ЗАПИСИ", title: info.note || "Запись в архив отсутствует!" };
  }
  return null;
}

function renderRecordingUI() {
  const rec = state.recording;
  const chip = $("recChip");
  const banner = $("recAlertBanner");

  if (chip) {
    if (state.recordingLoading && !rec) {
      chip.classList.remove("is-danger");
      chip.innerHTML = `<span class="dot dot-warn"></span><span class="mono">Архив: ...</span>`;
    } else if (!rec || !rec.summary) {
      chip.classList.remove("is-danger");
      chip.innerHTML = `<span class="dot dot-warn"></span><span class="mono">Архив: —</span>`;
    } else {
      const s = rec.summary;
      const badOn = s.online_not_recording || 0;
      const recOk = s.recording || 0;
      const tot = s.total || 0;
      chip.classList.toggle("is-danger", badOn > 0);
      if (badOn > 0) {
        chip.innerHTML = `<span class="dot dot-off"></span><span class="mono">Нет записи: ${badOn}</span>`;
        chip.title = `ВНИМАНИЕ: ${badOn} онлайн-камер не пишут в архив! Записывают: ${recOk}/${tot}. Проверено в ${rec.checked_at || "—"}`;
      } else if (s.idle > 0) {
        chip.innerHTML = `<span class="dot dot-warn"></span><span class="mono">Запись: ${recOk}/${tot}</span>`;
        chip.title = `Запись идёт: ${recOk}, пауза/события: ${s.idle}, нет записи: ${s.not_recording}. Проверено в ${rec.checked_at || "—"}`;
      } else {
        chip.innerHTML = `<span class="dot dot-ok"></span><span class="mono">Запись: ${recOk}/${tot}</span>`;
        chip.title = `Все активные камеры записываются в архив (${recOk}/${tot}). Проверено в ${rec.checked_at || "—"}`;
      }
    }
  }

  if (banner) {
    const badList = (rec?.channels || []).filter((c) => c.online_not_recording);
    if (!badList.length) {
      banner.classList.add("hidden");
      banner.innerHTML = "";
    } else {
      const itemsTxt = badList
        .slice(0, 6)
        .map((c) => `CH ${String(c.channel).padStart(2, "0")} ${c.name} (${c.host || c.nvr_name})`)
        .join(", ");
      const more = badList.length > 6 ? ` и ещё ${badList.length - 6}` : "";
      banner.innerHTML = `<span><strong>ВНИМАНИЕ — нет записи в архив (${badList.length}):</strong> камеры показывают онлайн, но не пишут на HDD: <span class="mono"></span></span>`;
      banner.querySelector(".mono").textContent = itemsTxt + more;
      banner.classList.remove("hidden");
    }
  }

  // Update per-card badges in place without touching live <canvas> decoders
  document.querySelectorAll("[data-rec-key]").forEach((el) => {
    const key = el.dataset.recKey;
    const info = recInfoForKey(key);
    const spec = recBadgeSpec(info);
    const card = el.closest(".cam-card");
    if (!spec) {
      el.classList.add("hidden");
      if (card) card.classList.remove("is-no-rec");
      return;
    }
    el.className = `cam-rec-badge ${spec.cls}`;
    el.title = spec.title;
    el.innerHTML = `<span class="dot ${spec.dot}"></span>${spec.text}`;
    if (card) card.classList.toggle("is-no-rec", Boolean(info.online_not_recording));
  });

  // Update problem counter so online-without-recording cameras are surfaced in "Проблемы"
  const run = state.run || {};
  const cams = run.cameras || [];
  if (cams.length) {
    const liveProb = cams.filter((c) => {
      const k = `${c.nvr_id || state.activeNvr || "nvr-1"}:${c.channel}`;
      return c.status !== "ok" || Boolean(recInfoForKey(k)?.online_not_recording);
    }).length;
    if ($("liveProbCnt")) $("liveProbCnt").textContent = liveProb;
  }
  if (state.section === "archive") renderArchCamSelect();
}

async function loadRecordingStatus(forceRefresh = false) {
  if (state.recordingLoading && !forceRefresh) return;
  state.recordingLoading = true;
  const btn = $("btnCheckRec");
  if (btn && forceRefresh) btn.disabled = true;
  renderRecordingUI();
  try {
    const url = `/api/recording?nvr=${encodeURIComponent(state.activeNvr)}&refresh=${forceRefresh ? 1 : 0}`;
    const res = await api(url);
    if (res.ok || res.channels) {
      state.recording = res;
      state.recordingByKey = res.by_key || {};
      if (forceRefresh) {
        const s = res.summary || {};
        const bad = s.online_not_recording || 0;
        showToast(
          bad > 0
            ? `Архив проверен: ВНИМАНИЕ — ${bad} онлайн-камер НЕ пишут в архив!`
            : `Архив проверен: запись идёт по ${s.recording || 0}/${s.total || 0} камерам`
        );
      }
    } else if (forceRefresh) {
      showToast(res.error || "Не удалось проверить запись в архив");
    }
  } finally {
    state.recordingLoading = false;
    if (btn) btn.disabled = false;
    renderRecordingUI();
  }
}

function renderNvrTabs() {
  const box = $("nvrTabs");
  const nvrs = state.data?.nvrs || [];
  box.innerHTML = "";

  if (nvrs.length > 1) {
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = `nvr-tab ${state.activeNvr === "all" ? "active" : ""}`;
    const totCams = nvrs.reduce((a, n) => a + (n.total || 0), 0);
    allBtn.innerHTML = `<span class="dot dot-cyan"></span><span>Все регистраторы</span><span class="nvr-tab-meta">${nvrs.length} · ${totCams} кам.</span>`;
    allBtn.addEventListener("click", () => selectNvr("all"));
    box.appendChild(allBtn);
  }

  for (const nvr of nvrs) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `nvr-tab ${state.activeNvr === nvr.id ? "active" : ""}`;
    const dotCls = !nvr.ok ? "dot-off" : nvr.problems > 0 ? "dot-warn" : "dot-ok";
    btn.innerHTML = `<span class="dot ${dotCls}"></span><span class="nvr-tab-name"></span><span class="nvr-tab-meta">${nvr.host}</span>`;
    btn.querySelector(".nvr-tab-name").textContent = nvr.name;
    btn.addEventListener("click", () => selectNvr(nvr.id));
    box.appendChild(btn);
  }
}

async function selectNvr(nvrId) {
  state.activeNvr = nvrId;
  state.liveSavedKeys.clear();
  await loadState(false);
}

function renderDateSelect() {
  const sel = $("dateSelect");
  const dates = state.data?.dates || [];
  sel.innerHTML = "";
  if (!dates.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "Нет снимков";
    sel.appendChild(opt);
    return;
  }
  for (const item of dates) {
    const opt = document.createElement("option");
    opt.value = item.date;
    const totalProb = Object.values(item.slots || {}).reduce((acc, s) => acc + (s.problems || 0), 0);
    opt.textContent = totalProb > 0 ? `${item.date} (!${totalProb})` : item.date;
    sel.appendChild(opt);
  }
  if (!state.selectedDate || !dates.some((x) => x.date === state.selectedDate)) {
    state.selectedDate = dates[0].date;
  }
  sel.value = state.selectedDate;
}

function buildCameraCard(cam, isLiveSection) {
  const card = document.createElement("article");
  const cls = cam.status === "warning" ? "is-warn" : cam.status !== "ok" ? "is-off" : "";
  card.className = `cam-card ${cls}`.trim();
  card.tabIndex = 0;

  const nvrId = cam.nvr_id || state.activeNvr || "nvr-1";
  const key = `${nvrId}:${cam.channel}`;
  const frame = document.createElement("div");
  frame.className = "cam-frame";

  if (isLiveSection) {
    if (cam.online !== false || cam.image_url) {
      const img = document.createElement("img");
      img.dataset.liveKey = key;
      img.dataset.nvrId = nvrId;
      img.dataset.camCh = String(cam.channel);
      img.dataset.camIp = cam.ip || "";
      img.dataset.camName = cam.name || "";
      if (cam.image_url) {
        img.src = `${cam.image_url}?t=${encodeURIComponent(state.run?.timestamp || Date.now())}`;
      } else if (state.liveRunning && cam.online !== false) {
        img.src = `/api/live-frame/${encodeURIComponent(nvrId)}/${cam.channel}?stream=${state.liveQuality}&save=0&ip=${encodeURIComponent(cam.ip || "")}&name=${encodeURIComponent(cam.name || "")}&t=${Date.now()}`;
      }
      img.alt = cam.name;
      frame.appendChild(img);

      if (HAS_WEBCODECS && cam.online !== false && !state.data?.demo_mode) {
        const cvs = document.createElement("canvas");
        cvs.className = "cam-video hidden";
        cvs.dataset.videoKey = key;
        cvs.dataset.nvrId = nvrId;
        cvs.dataset.camCh = String(cam.channel);
        frame.appendChild(cvs);
      }
    } else {
      const ph = document.createElement("div");
      ph.className = "cam-placeholder";
      ph.textContent = "НЕТ СИГНАЛА";
      frame.appendChild(ph);
    }
  } else {
    if (cam.image_url) {
      const img = document.createElement("img");
      img.src = `${cam.image_url}?t=${encodeURIComponent(state.run?.timestamp || Date.now())}`;
      img.alt = cam.name;
      img.loading = "lazy";
      frame.appendChild(img);
    } else {
      const ph = document.createElement("div");
      ph.className = "cam-placeholder";
      ph.textContent = cam.status === "offline" ? "НЕТ СИГНАЛА" : "НЕТ СНИМКА";
      frame.appendChild(ph);
    }
  }

  if (state.activeNvr === "all" && cam.nvr_name) {
    const tag = document.createElement("span");
    tag.className = "cam-nvr-tag";
    tag.textContent = cam.nvr_name;
    frame.appendChild(tag);
  }

  if (isLiveSection) {
    const recEl = document.createElement("span");
    recEl.dataset.recKey = key;
    const rInfo = recInfoForKey(key);
    const rSpec = recBadgeSpec(rInfo);
    if (rSpec) {
      recEl.className = `cam-rec-badge ${rSpec.cls}`;
      recEl.title = rSpec.title;
      recEl.innerHTML = `<span class="dot ${rSpec.dot}"></span>${rSpec.text}`;
      if (rInfo?.online_not_recording) card.classList.add("is-no-rec");
    } else {
      recEl.className = "cam-rec-badge hidden";
    }
    frame.appendChild(recEl);
  }

  const scrim = document.createElement("div");
  scrim.className = "cam-scrim";
  const issueTxt = (cam.issues && cam.issues[0]) || cam.ip || "—";
  const badgeText = isLiveSection && state.liveRunning && cam.online !== false ? "LIVE" : statusLabel(cam.status);
  const dotCls = isLiveSection && state.liveRunning && cam.online !== false ? "dot-live" : statusDotClass(cam.status);
  scrim.innerHTML = `
    <div class="cam-row">
      <div class="cam-id-name">
        <span class="cam-ch">CH ${String(cam.channel).padStart(2, "0")}</span>
        <span class="cam-name"></span>
      </div>
      <span class="cam-status"><span class="dot ${dotCls}"></span>${badgeText}</span>
    </div>
    <div class="cam-sub">
      <span class="${cam.issues?.length ? "cam-issue" : "mono"}"></span>
      <span class="mono" data-live-time="${key}">${isLiveSection && state.liveRunning ? "LIVE" : (cam.captured_at || "--:--")}</span>
    </div>
  `;
  scrim.querySelector(".cam-name").textContent = cam.name;
  scrim.querySelector(".cam-sub > span").textContent = issueTxt;

  frame.appendChild(scrim);
  card.appendChild(frame);
  card.addEventListener("click", () => openCamModal(cam, isLiveSection ? "live" : "current"));
  card.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openCamModal(cam, isLiveSection ? "live" : "current");
    }
  });
  return card;
}

function renderLiveGrid() {
  const grid = $("liveGrid");
  grid.className = `camera-grid cols-${state.cols}`;
  const cams = (state.run?.cameras || []).filter((c) => {
    if (state.liveFilter !== "problems") return true;
    const k = `${c.nvr_id || state.activeNvr || "nvr-1"}:${c.channel}`;
    return c.status !== "ok" || Boolean(recInfoForKey(k)?.online_not_recording);
  });
  if (!cams.length) {
    grid.innerHTML = `<div class="muted mono" style="padding:28px 8px;">${
      state.liveFilter === "problems" ? "Проблемных камер нет — все в сети." : "Камеры не найдены. Нажмите «+ Добавить NVR»."
    }</div>`;
    return;
  }
  grid.innerHTML = "";
  for (const cam of cams) grid.appendChild(buildCameraCard(cam, true));
}

function renderSnapGrid() {
  const grid = $("snapGrid");
  grid.className = `camera-grid cols-${state.cols}`;
  const cams = (state.run?.cameras || []).filter((c) =>
    state.snapFilter === "problems" ? c.status !== "ok" : true
  );
  if (!cams.length) {
    grid.innerHTML = `<div class="muted mono" style="padding:28px 8px;">${
      state.snapFilter === "problems" ? "Проблемных снимков в этом срезе нет." : "Снимков в этой папке пока нет — нажмите «Снять все сейчас»."
    }</div>`;
    return;
  }
  grid.innerHTML = "";
  for (const cam of cams) grid.appendChild(buildCameraCard(cam, false));
}

function stopRtspMuxWall() {
  if (state.liveMuxAbort) {
    try { state.liveMuxAbort.abort(); } catch {}
    state.liveMuxAbort = null;
  }
  for (const dec of state.liveDecoders.values()) {
    try { if (dec && dec.state !== "closed") dec.close(); } catch {}
  }
  state.liveDecoders.clear();
  state.liveRtspActiveKeys.clear();
  state.liveRtspFallbackKeys.clear();
}

function clearLiveTimer() {
  state.liveGen += 1;
  stopRtspMuxWall();
  if (state.liveTimer) {
    clearTimeout(state.liveTimer);
    state.liveTimer = null;
  }
}

function isImgVisibleInViewport(el) {
  const r = el.getBoundingClientRect();
  return r.bottom > -80 && r.top < window.innerHeight + 160 && r.width > 0;
}

let _greenProbeCanvas = null;
let _greenProbeCtx = null;

function isGreenCorruptFrame(vframe) {
  // Detects YUV (0,0,0) / DXVA NV12 / H.265+ broken-reference green frames (avg RGB ~ 1, 82, 1)
  try {
    if (!_greenProbeCanvas) {
      _greenProbeCanvas = document.createElement("canvas");
      _greenProbeCanvas.width = 16;
      _greenProbeCanvas.height = 12;
      _greenProbeCtx = _greenProbeCanvas.getContext("2d", { alpha: false, willReadFrequently: true });
    }
    if (!_greenProbeCtx) return false;
    _greenProbeCtx.drawImage(vframe, 0, 0, 16, 12);
    const data = _greenProbeCtx.getImageData(0, 0, 16, 12).data;
    let greenPx = 0;
    const total = 192;
    for (let i = 0; i < data.length; i += 4) {
      const r = data[i];
      const g = data[i + 1];
      const b = data[i + 2];
      if (r < 35 && b < 35 && g > 55 && (g - r) > 38 && (g - b) > 38) greenPx += 1;
    }
    return greenPx >= Math.floor(total * 0.7);
  } catch {
    return false;
  }
}

function b64ToBytes(b64) {
  if (!b64) return null;
  try {
    const bin = atob(b64);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return arr;
  } catch {
    return null;
  }
}

function stripEpBytes(nal) {
  const out = [];
  for (let i = 0; i < nal.length; i++) {
    if (i + 2 < nal.length && nal[i] === 0 && nal[i + 1] === 0 && nal[i + 2] === 3) {
      out.push(0, 0);
      i += 2;
    } else {
      out.push(nal[i]);
    }
  }
  return new Uint8Array(out);
}

function buildAvcDescription(sps, pps) {
  if (!sps || !pps || sps.length < 4) return null;
  const out = new Uint8Array(11 + sps.length + pps.length);
  let p = 0;
  out[p++] = 1; // configurationVersion
  out[p++] = sps[1]; // AVCProfileIndication
  out[p++] = sps[2]; // profile_compatibility
  out[p++] = sps[3]; // AVCLevelIndication
  out[p++] = 0xFF; // lengthSizeMinusOne = 3 (4-byte NAL lengths)
  out[p++] = 0xE1; // numOfSPS = 1
  out[p++] = (sps.length >> 8) & 0xFF;
  out[p++] = sps.length & 0xFF;
  out.set(sps, p); p += sps.length;
  out[p++] = 1; // numOfPPS = 1
  out[p++] = (pps.length >> 8) & 0xFF;
  out[p++] = pps.length & 0xFF;
  out.set(pps, p);
  return out;
}

function buildHevcDescription(vps, sps, pps) {
  if (!sps || !pps) return null;
  const rbsp = stripEpBytes(sps);
  const ptlByte1 = rbsp.length >= 4 ? rbsp[3] : 0x01;
  const compat = rbsp.length >= 8 ? rbsp.subarray(4, 8) : new Uint8Array([0x60, 0, 0, 0]);
  const constr = rbsp.length >= 14 ? rbsp.subarray(8, 14) : new Uint8Array([0xB0, 0, 0, 0, 0, 0]);
  const levelIdc = rbsp.length >= 15 && rbsp[14] >= 30 ? rbsp[14] : 120;

  const arrays = [];
  if (vps && vps.length) arrays.push({ type: 32, nal: vps });
  arrays.push({ type: 33, nal: sps });
  arrays.push({ type: 34, nal: pps });

  let totalLen = 23;
  for (const a of arrays) totalLen += 5 + a.nal.length;
  const out = new Uint8Array(totalLen);
  let p = 0;
  out[p++] = 1; // configurationVersion
  out[p++] = ptlByte1;
  out.set(compat, p); p += 4;
  out.set(constr, p); p += 6;
  out[p++] = levelIdc;
  out[p++] = 0xF0; out[p++] = 0x00; // min_spatial_segmentation_idc
  out[p++] = 0xFC; // parallelismType
  out[p++] = 0xFD; // chromaFormat = 1 (4:2:0)
  out[p++] = 0xF8; // bitDepthLumaMinus8 = 0
  out[p++] = 0xF8; // bitDepthChromaMinus8 = 0
  out[p++] = 0x00; out[p++] = 0x00; // avgFrameRate
  out[p++] = 0x0F; // constantFrameRate=0, numTemporalLayers=1, temporalIdNested=1, lengthSizeMinusOne=3 (4 bytes)
  out[p++] = arrays.length;
  for (const a of arrays) {
    out[p++] = 0x80 | (a.type & 0x3F);
    out[p++] = 0x00; out[p++] = 0x01; // numNalus = 1
    out[p++] = (a.nal.length >> 8) & 0xFF;
    out[p++] = a.nal.length & 0xFF;
    out.set(a.nal, p); p += a.nal.length;
  }
  return out;
}

function annexBToLengthPrefixed(annexB, isH265, stripParamSets = true) {
  // Split Annex-B (00 00 00 01 or 00 00 01) into NAL units and pack with 4-byte big-endian length prefix (AVCC/HVCC)
  const nals = [];
  const n = annexB.length;
  let i = 0;
  const findStart = (from) => {
    for (let k = from; k + 2 < n; k++) {
      if (annexB[k] === 0 && annexB[k + 1] === 0) {
        if (annexB[k + 2] === 1) return { pos: k, len: 3 };
        if (k + 3 < n && annexB[k + 2] === 0 && annexB[k + 3] === 1) return { pos: k, len: 4 };
      }
    }
    return null;
  };
  let cur = findStart(0);
  while (cur) {
    const nalStart = cur.pos + cur.len;
    const next = findStart(nalStart);
    const nalEnd = next ? next.pos : n;
    if (nalEnd > nalStart) {
      const nal = annexB.subarray(nalStart, nalEnd);
      if (stripParamSets) {
        const nt = isH265 ? ((nal[0] >> 1) & 0x3F) : (nal[0] & 0x1F);
        const isParam = isH265 ? (nt === 32 || nt === 33 || nt === 34) : (nt === 7 || nt === 8);
        if (!isParam) nals.push(nal);
      } else {
        nals.push(nal);
      }
    }
    cur = next;
    i = nalEnd;
  }
  if (!nals.length) return annexB;
  let outLen = 0;
  for (const nal of nals) outLen += 4 + nal.length;
  const out = new Uint8Array(outLen);
  const dv = new DataView(out.buffer);
  let off = 0;
  for (const nal of nals) {
    dv.setUint32(off, nal.length, false);
    off += 4;
    out.set(nal, off);
    off += nal.length;
  }
  return out;
}

async function resolveWebCodecsConfig(cfgObj, preferSwH264, forceSoftware) {
  const rawCodec = (cfgObj.raw_codec || "h264").toLowerCase();
  const isH265 = rawCodec === "h265";
  const vps = b64ToBytes(cfgObj.vps_b64);
  const sps = b64ToBytes(cfgObj.sps_b64);
  const pps = b64ToBytes(cfgObj.pps_b64);
  const candidates = [];

  if (isH265) {
    const hvcc = buildHevcDescription(vps, sps, pps);
    const baseCodec = cfgObj.codec || "hev1.1.6.L120.B0";
    const hvc1Base = baseCodec.startsWith("hev1.") ? ("hvc1." + baseCodec.slice(5)) : baseCodec;
    const hev1Base = baseCodec.startsWith("hvc1.") ? ("hev1." + baseCodec.slice(5)) : baseCodec;
    const hvc1List = [...new Set([hvc1Base, "hvc1.1.6.L120.90", "hvc1.1.6.L123.B0", "hvc1.1.6.L150.B0", "hvc1.1.6.L93.B0"])];
    const hev1List = [...new Set([hev1Base, "hev1.1.6.L120.90", "hev1.1.6.L123.B0", "hev1.1.6.L150.B0", "hev1.1.6.L93.B0"])];
    const accelOrder = forceSoftware ? ["prefer-software", "no-preference"] : ["no-preference", "prefer-hardware", "prefer-software"];

    // 1. Try HVCC description (length-prefixed) first — works reliably on Windows Chrome where hevc annexb fails!
    if (hvcc) {
      for (const hw of accelOrder) {
        for (const c of [...hvc1List, ...hev1List]) {
          candidates.push({ cfg: { codec: c, description: hvcc, hardwareAcceleration: hw }, lengthPrefixed: true, isH265: true });
        }
      }
    }
    // 2. Try Annex-B mode (with and without optimizeForLatency)
    for (const hw of accelOrder) {
      for (const c of [...hev1List, ...hvc1List]) {
        candidates.push({ cfg: { codec: c, hardwareAcceleration: hw, hevc: { format: "annexb" } }, lengthPrefixed: false, isH265: true });
        candidates.push({ cfg: { codec: c, hardwareAcceleration: hw, optimizeForLatency: true, hevc: { format: "annexb" } }, lengthPrefixed: false, isH265: true });
      }
    }
  } else {
    const avcc = buildAvcDescription(sps, pps);
    const h264Codecs = [...new Set([cfgObj.codec || "avc1.42e01e", "avc1.4d001f", "avc1.640028", "avc1.640032"])];
    const accelOrder = preferSwH264 ? ["prefer-software", "no-preference"] : ["no-preference", "prefer-software"];
    for (const hw of accelOrder) {
      for (const c of h264Codecs) {
        candidates.push({ cfg: { codec: c, hardwareAcceleration: hw, optimizeForLatency: true, avc: { format: "annexb" } }, lengthPrefixed: false, isH265: false });
      }
    }
    if (avcc) {
      for (const hw of accelOrder) {
        for (const c of h264Codecs) {
          candidates.push({ cfg: { codec: c, description: avcc, hardwareAcceleration: hw }, lengthPrefixed: true, isH265: false });
        }
      }
    }
  }

  for (const item of candidates) {
    try {
      const sup = await VideoDecoder.isConfigSupported(item.cfg);
      if (sup && sup.supported) return item;
    } catch {}
  }
  return null;
}

function drawVideoFrameToCanvas(canvas, vframe) {
  const w = vframe.displayWidth || vframe.codedWidth || 640;
  const h = vframe.displayHeight || vframe.codedHeight || 360;
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  const ctx = canvas.getContext("2d", { alpha: false });
  if (ctx) ctx.drawImage(vframe, 0, 0, w, h);
  if (canvas.classList.contains("hidden")) canvas.classList.remove("hidden");
}

async function runBinaryMuxStream(targets, streamQuality, abortCtrl, onDecoderCreated, onTargetFallback) {
  if (!targets.length || !HAS_WEBCODECS) return;
  const camsArg = targets.map((t) => `${t.nvrId}:${t.channel}`).join(",");
  const url = `/api/live-mux?cams=${encodeURIComponent(camsArg)}&stream=${encodeURIComponent(streamQuality)}&t=${Date.now()}`;
  const isMultiWall = targets.length > 1;

  const slots = targets.map((t) => ({
    ...t,
    decoder: null,
    configured: false,
    gotKey: false,
    failed: false,
    errCount: 0,
    greenCount: 0,
    totalDecoded: 0,
    retriedSoftware: false,
    lastCfgObj: null,
    pendingChunks: [],
    framesInSec: 0,
    fpsWindowStart: performance.now(),
    configuring: false,
  }));

  const decodeChunkOnSlot = (slot, isKey, tsMs, bytes) => {
    if (!slot.configured || !slot.decoder || slot.decoder.state !== "configured") return;
    if (!slot.gotKey) {
      if (!isKey) return;
      slot.gotKey = true;
    }
    if (!isKey && slot.decoder.decodeQueueSize > 10) {
      // Never feed orphaned P-frames after a drop: resync cleanly on next IDR keyframe
      slot.gotKey = false;
      return;
    }
    try {
      const dataBytes = slot.useLengthPrefixed
        ? annexBToLengthPrefixed(bytes, slot.isH265, true)
        : bytes;
      slot.decoder.decode(
        new EncodedVideoChunk({
          type: isKey ? "key" : "delta",
          timestamp: tsMs * 1000,
          data: dataBytes,
        })
      );
    } catch {
      slot.gotKey = false;
    }
  };

  const failSlot = (slot) => {
    if (slot.failed) return;
    slot.failed = true;
    try { if (slot.decoder && slot.decoder.state !== "closed") slot.decoder.close(); } catch {}
    slot.decoder = null;
    if (slot.canvas) slot.canvas.classList.add("hidden");
    if (typeof onTargetFallback === "function") onTargetFallback(slot);
  };

  const configureSlot = async (slot, cfgObj, forceSoftware = false) => {
    if (slot.failed || slot.configuring || abortCtrl.signal.aborted) return;
    slot.configuring = true;
    slot.lastCfgObj = cfgObj;
    try {
      const rawCodec = (cfgObj.raw_codec || "h264").toLowerCase();
      // On Windows Intel/AMD iGPU, D3D11 DXVA often caps concurrent hardware decoders at 3-4 streams
      // and outputs green NV12 frames on cameras 4+. Software H.264 on sub-streams has zero cap and zero green bugs.
      const preferSwH264 = forceSoftware || (rawCodec !== "h265" && (isMultiWall || streamQuality === "sub"));
      const picked = await resolveWebCodecsConfig(cfgObj, preferSwH264, forceSoftware);
      if (!picked || abortCtrl.signal.aborted) {
        failSlot(slot);
        return;
      }
      const chosenCfg = picked.cfg;
      slot.useLengthPrefixed = picked.lengthPrefixed;
      slot.isH265 = picked.isH265;
      if (slot.decoder && slot.decoder.state !== "closed") {
        try { slot.decoder.close(); } catch {}
      }
      const dec = new VideoDecoder({
        output: (vframe) => {
          try {
            if (!abortCtrl.signal.aborted && slot.canvas && slot.canvas.isConnected) {
              slot.totalDecoded += 1;
              const shouldProbe = slot.totalDecoded <= 12 || slot.greenCount > 0 || (slot.totalDecoded % 8 === 0);
              if (shouldProbe && isGreenCorruptFrame(vframe)) {
                slot.greenCount += 1;
                if (slot.greenCount === 3 && !slot.retriedSoftware && slot.lastCfgObj) {
                  slot.retriedSoftware = true;
                  slot.configured = false;
                  slot.gotKey = false;
                  const oldDec = slot.decoder;
                  slot.decoder = null;
                  setTimeout(() => {
                    try { if (oldDec && oldDec.state !== "closed") oldDec.close(); } catch {}
                    configureSlot(slot, slot.lastCfgObj, true);
                  }, 0);
                } else if (slot.greenCount >= 6) {
                  // Stream codec (e.g. Hikvision H.265+ Smart Codec) cannot be decoded cleanly by browser WebCodecs:
                  // switch just this camera seamlessly to crisp NVR-decoded HTTP Keep-Alive Live.
                  setTimeout(() => failSlot(slot), 0);
                }
                return;
              }
              slot.greenCount = 0;
              drawVideoFrameToCanvas(slot.canvas, vframe);
              slot.errCount = 0;
              slot.framesInSec += 1;
              const now = performance.now();
              if (now - slot.fpsWindowStart >= 1000) {
                const fps = Math.round((slot.framesInSec * 1000) / (now - slot.fpsWindowStart));
                slot.framesInSec = 0;
                slot.fpsWindowStart = now;
                if (slot.timeEl) slot.timeEl.textContent = `RTSP ${fps} FPS`;
              } else if (slot.timeEl && !slot.timeEl.textContent.startsWith("RTSP ")) {
                slot.timeEl.textContent = "RTSP LIVE";
              }
            }
          } finally {
            vframe.close();
          }
        },
        error: () => {
          slot.errCount += 1;
          slot.gotKey = false;
          if (slot.errCount >= 3) {
            failSlot(slot);
          } else {
            slot.configured = false;
            try { if (slot.decoder && slot.decoder.state !== "closed") slot.decoder.close(); } catch {}
            slot.decoder = null;
            configureSlot(slot, cfgObj, true);
          }
        },
      });
      dec.configure(chosenCfg);
      slot.decoder = dec;
      slot.configured = true;
      slot.gotKey = false;
      if (typeof onDecoderCreated === "function") onDecoderCreated(slot.key, dec);
      if (slot.pendingChunks.length) {
        const queued = slot.pendingChunks.splice(0);
        for (const q of queued) decodeChunkOnSlot(slot, q.isKey, q.tsMs, q.bytes);
      }
    } catch {
      failSlot(slot);
    } finally {
      slot.configuring = false;
    }
  };

  try {
    const resp = await fetch(url, { signal: abortCtrl.signal, cache: "no-store" });
    if (!resp.ok || !resp.body) {
      slots.forEach(failSlot);
      return;
    }
    const reader = resp.body.getReader();
    let buf = new Uint8Array(0);

    while (!abortCtrl.signal.aborted) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || !value.byteLength) continue;

      const merged = new Uint8Array(buf.length + value.byteLength);
      merged.set(buf, 0);
      merged.set(value, buf.length);
      buf = merged;

      let off = 0;
      const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
      while (buf.length - off >= 12) {
        const msgType = buf[off];
        const camIdx = buf[off + 1];
        const flags = dv.getUint16(off + 2, false);
        const tsMs = dv.getUint32(off + 4, false);
        const plen = dv.getUint32(off + 8, false);
        if (buf.length - off < 12 + plen) break;

        const payload = buf.subarray(off + 12, off + 12 + plen);
        off += 12 + plen;

        const slot = slots[camIdx];
        if (!slot || slot.failed) continue;

        if (msgType === 1) {
          try {
            const cfgObj = JSON.parse(new TextDecoder().decode(payload));
            const sameCfg =
              slot.configured &&
              !slot.configuring &&
              slot.lastCfgObj &&
              slot.lastCfgObj.codec === cfgObj.codec &&
              slot.lastCfgObj.raw_codec === cfgObj.raw_codec &&
              (slot.lastCfgObj.sps_b64 || "") === (cfgObj.sps_b64 || "");
            if (!sameCfg) configureSlot(slot, cfgObj);
          } catch {}
        } else if (msgType === 2) {
          const isKey = (flags & 1) !== 0;
          const copyBytes = payload.slice();
          if (slot.configuring || !slot.configured) {
            if (isKey) {
              slot.pendingChunks = [{ isKey: true, tsMs, bytes: copyBytes }];
            } else if (slot.pendingChunks.length > 0) {
              if (slot.pendingChunks.length < 24) {
                slot.pendingChunks.push({ isKey: false, tsMs, bytes: copyBytes });
              } else {
                // Overflowed while configuring: drop whole GOP so we wait for next clean IDR keyframe
                slot.pendingChunks = [];
              }
            }
            continue;
          }
          decodeChunkOnSlot(slot, isKey, tsMs, copyBytes);
        } else if (msgType === 3) {
          failSlot(slot);
        }
      }
      if (off > 0) buf = buf.slice(off);
    }
  } catch (err) {
    if (!abortCtrl.signal.aborted) {
      slots.forEach(failSlot);
    }
  }
}

function scheduleLiveTick(delay = 120) {
  clearLiveTimer();
  if (state.section !== "live" || !state.liveRunning) return;
  const gen = state.liveGen;
  state.liveTimer = setTimeout(() => {
    startRtspWallStream(gen);
    startLiveWorkerPool(gen);
  }, delay);
}

function startRtspWallStream(gen) {
  if (!HAS_WEBCODECS || state.data?.demo_mode) return;
  const modalOpen = !$("camModal").classList.contains("hidden");
  if (modalOpen || document.hidden || state.liveGen !== gen) return;

  const canvases = Array.from(document.querySelectorAll("#liveGrid canvas[data-video-key]"));
  if (!canvases.length) return;

  const targets = canvases.slice(0, 16).map((cvs) => {
    const key = cvs.dataset.videoKey;
    state.liveRtspActiveKeys.add(key);
    return {
      key,
      nvrId: cvs.dataset.nvrId,
      channel: Number(cvs.dataset.camCh),
      canvas: cvs,
      timeEl: document.querySelector(`[data-live-time="${key}"]`),
    };
  });

  const abortCtrl = new AbortController();
  state.liveMuxAbort = abortCtrl;
  runBinaryMuxStream(
    targets,
    state.liveQuality,
    abortCtrl,
    (key, dec) => state.liveDecoders.set(key, dec),
    (slot) => {
      if (slot.canvas) slot.canvas.classList.add("hidden");
      state.liveRtspActiveKeys.delete(slot.key);
      state.liveRtspFallbackKeys.add(slot.key);
      state.liveBackoffUntil.delete(slot.key);
      if (slot.timeEl) slot.timeEl.textContent = "LIVE";
    }
  );
}

function fetchOneLiveCard(img) {
  return new Promise((resolve) => {
    const key = img.dataset.liveKey;
    const nvrId = img.dataset.nvrId;
    const ch = img.dataset.camCh;
    const ip = img.dataset.camIp || "";
    const name = img.dataset.camName || "";

    const loader = new Image();
    let done = false;
    const finish = (ok) => {
      if (done) return;
      done = true;
      clearTimeout(guard);
      if (ok) {
        state.liveBackoffUntil.delete(key);
      } else {
        state.liveBackoffUntil.set(key, Date.now() + 8000);
      }
      resolve(ok);
    };
    const guard = setTimeout(() => finish(false), 5500);
    loader.onload = () => {
      if (state.section === "live" && state.liveRunning && img.isConnected) {
        img.src = loader.src;
        const tEl = document.querySelector(`[data-live-time="${key}"]`);
        if (tEl && !state.liveRtspActiveKeys.has(key)) tEl.textContent = new Date().toTimeString().slice(0, 8);
      }
      finish(true);
    };
    loader.onerror = () => finish(false);
    loader.src = `/api/live-frame/${encodeURIComponent(nvrId)}/${ch}?stream=${state.liveQuality}&save=0&ip=${encodeURIComponent(ip)}&name=${encodeURIComponent(name)}&t=${Date.now()}`;
  });
}

function startLiveWorkerPool(gen) {
  const inFlight = new Set();
  const lastFetched = new Map();
  let rrCursor = 0;
  const concurrency = 4;

  const pickNextImg = () => {
    const all = Array.from(document.querySelectorAll("#liveGrid img[data-live-key]")).filter((img) => {
      const k = img.dataset.liveKey;
      // Skip cameras actively decoding real 25 FPS RTSP H.264/H.265 video
      return !state.liveRtspActiveKeys.has(k);
    });
    if (!all.length) return null;
    const now = Date.now();
    const minInterval = state.liveQuality === "main" ? 300 : 140;
    const visible = all.filter(isImgVisibleInViewport);
    const pool = visible.length ? visible : all;

    for (let offset = 0; offset < pool.length; offset++) {
      const idx = (rrCursor + offset) % pool.length;
      const img = pool[idx];
      const key = img.dataset.liveKey;
      if (inFlight.has(key)) continue;
      if ((state.liveBackoffUntil.get(key) || 0) > now) continue;
      if (now - (lastFetched.get(key) || 0) < minInterval) continue;
      rrCursor = (idx + 1) % pool.length;
      return img;
    }
    return null;
  };

  const workerLoop = async () => {
    while (state.liveGen === gen && state.section === "live" && state.liveRunning) {
      const modalOpen = !$("camModal").classList.contains("hidden");
      if (modalOpen || document.hidden) {
        await new Promise((r) => setTimeout(r, 250));
        continue;
      }
      const img = pickNextImg();
      if (!img) {
        await new Promise((r) => setTimeout(r, 120));
        continue;
      }
      const key = img.dataset.liveKey;
      inFlight.add(key);
      await fetchOneLiveCard(img);
      lastFetched.set(key, Date.now());
      inFlight.delete(key);
    }
  };

  for (let w = 0; w < concurrency; w++) {
    workerLoop();
  }
}

function updateModalContent(cam, slotLabel) {
  $("modalNvrBadge").textContent = cam.nvr_name || cam.nvr_id || "NVR";
  $("modalCh").textContent = `CH ${String(cam.channel).padStart(2, "0")}`;
  $("modalTitle").textContent = cam.name;
  const img = $("modalImg");
  if (cam.image_url) {
    img.src = `${cam.image_url}?t=${Date.now()}`;
    img.style.display = "block";
  } else {
    img.removeAttribute("src");
    img.style.display = "none";
  }
  const m = cam.metrics || {};
  const rKey = `${cam.nvr_id || state.activeNvr || "nvr-1"}:${cam.channel}`;
  const rInfo = recInfoForKey(rKey);
  const recTxt = rInfo ? ` | Архив HDD: ${rInfo.note || rInfo.status}` : "";
  $("modalMeta").textContent =
    `Папка: ${slotLabel} | Статус: ${statusLabel(cam.status)} | IP: ${cam.ip || "—"} | Метод: ${cam.method || "—"} | ` +
    `${m.width || 0}×${m.height || 0} | Яркость: ${m.mean_luma ?? "—"}${recTxt}`;
  const issEl = $("modalIssues");
  const allIssues = [...(cam.issues || [])];
  if (rInfo?.online_not_recording) allIssues.push(`Архив HDD: ${rInfo.note || "нет записи"}`);
  const hasIssues = Boolean(allIssues.length);
  issEl.textContent = hasIssues ? `Проблема: ${allIssues.join(" · ")}` : "Проблем не обнаружено.";
  issEl.classList.toggle("is-info", !hasIssues);
}

function stopModalStream() {
  if (state.modalMuxAbort) {
    try { state.modalMuxAbort.abort(); } catch {}
    state.modalMuxAbort = null;
  }
  if (state.modalDecoder) {
    try { if (state.modalDecoder.state !== "closed") state.modalDecoder.close(); } catch {}
    state.modalDecoder = null;
  }
  const cvs = $("modalCanvas");
  if (cvs) cvs.classList.add("hidden");
  const img = $("modalImg");
  if (state.modalSlot === "live" && img) img.src = "";
  $("btnLiveQuality").classList.add("hidden");
}

function closeCamModal() {
  stopModalStream();
  $("camModal").classList.add("hidden");
  if (state.section === "live" && state.liveRunning) scheduleLiveTick(120);
}

function openCamModal(cam, startMode = "live") {
  clearLiveTimer();
  stopModalStream();
  state.activeCam = cam;
  $("customCamDetails").open = cam.status !== "ok" && (cam.issues || []).some((x) => x.includes("403") || x.includes("Custom"));
  $("ovSnapUrl").value = "";
  $("ovRtspUrl").value = "";
  $("ovUser").value = "";
  $("ovPass").value = "";
  $("camModal").classList.remove("hidden");
  switchModalSlot(startMode === "live" && cam.online !== false ? "live" : "current");
}

async function switchModalSlot(mslot) {
  if (!state.activeCam) return;
  if (state.modalSlot === "live" && mslot !== "live") stopModalStream();
  state.modalSlot = mslot;
  document.querySelectorAll("#modalCompareGroup .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mslot === mslot);
  });
  $("btnLiveQuality").classList.toggle("hidden", mslot !== "live");
  $("btnLiveQuality").textContent = state.liveQuality === "main" ? "Поток: HD" : "Поток: SUB";

  const cam = state.activeCam;
  const nvrId = cam.nvr_id || state.activeNvr || "nvr-1";

  if (mslot === "live") {
    stopModalStream();
    $("btnLiveQuality").classList.remove("hidden");
    const img = $("modalImg");
    const cvs = $("modalCanvas");
    if (cam.image_url) {
      img.src = `${cam.image_url}?t=${Date.now()}`;
      img.style.display = "block";
    } else {
      img.removeAttribute("src");
      img.style.display = "none";
    }
    $("modalNvrBadge").textContent = cam.nvr_name || nvrId;
    $("modalCh").textContent = `CH ${String(cam.channel).padStart(2, "0")}`;
    $("modalTitle").textContent = cam.name;
    const issEl = $("modalIssues");
    const rInfo = recInfoForKey(`${nvrId}:${cam.channel}`);
    const recSuffix = rInfo ? ` | Архив HDD: ${rInfo.note || rInfo.status}` : "";
    const noRecWarn = Boolean(rInfo?.online_not_recording);
    issEl.classList.toggle("is-info", !noRecWarn);

    if (HAS_WEBCODECS && !state.data?.demo_mode) {
      $("modalMeta").textContent = `Режим: LIVE RTSP H.264/H.265 (${state.liveQuality.toUpperCase()}) | IP: ${cam.ip || "—"}${recSuffix}`;
      issEl.textContent = noRecWarn
        ? `ВНИМАНИЕ — камера онлайн, но НЕ записывает в архив: ${rInfo.note || "нет записей за 24ч"}`
        : "Идёт прямой видеопоток с регистратора (RTSP 554 -> WebCodecs 25 FPS).";
      const abortCtrl = new AbortController();
      state.modalMuxAbort = abortCtrl;
      runBinaryMuxStream(
        [{ key: `modal:${nvrId}:${cam.channel}`, nvrId, channel: Number(cam.channel), canvas: cvs, timeEl: null }],
        state.liveQuality,
        abortCtrl,
        (_, dec) => {
          state.modalDecoder = dec;
          img.style.display = "none";
        },
        () => {
          if (abortCtrl.signal.aborted) return;
          cvs.classList.add("hidden");
          img.style.display = "block";
          img.src = `/api/live/${encodeURIComponent(nvrId)}/${cam.channel}?stream=${state.liveQuality}&fps=12&save_photo=0&ip=${encodeURIComponent(cam.ip || "")}&name=${encodeURIComponent(cam.name || "")}&t=${Date.now()}`;
          if (!noRecWarn) issEl.textContent = "RTSP-кодек не поддерживается браузером — включён резервный MJPEG-поток.";
        }
      );
    } else {
      img.style.display = "block";
      img.src = `/api/live/${encodeURIComponent(nvrId)}/${cam.channel}?stream=${state.liveQuality}&fps=12&save_photo=0&ip=${encodeURIComponent(cam.ip || "")}&name=${encodeURIComponent(cam.name || "")}&t=${Date.now()}`;
      $("modalMeta").textContent = `Режим: LIVE (${state.liveQuality.toUpperCase()}) | IP: ${cam.ip || "—"}${recSuffix}`;
      issEl.textContent = noRecWarn
        ? `ВНИМАНИЕ — камера онлайн, но НЕ записывает в архив: ${rInfo.note || "нет записей за 24ч"}`
        : "Идёт непрерывный живой поток.";
    }
    return;
  }

  if (mslot === "current") {
    updateModalContent(cam, `${state.run?.date || "—"} / ${slotLabelRu(state.run?.slot)}`);
    return;
  }

  const slotKey = mslot;
  const slotTitle = slotLabelRu(slotKey);
  if (!state.selectedDate) return;
  const res = await api(`/api/run?date=${encodeURIComponent(state.selectedDate)}&slot=${encodeURIComponent(slotKey)}&nvr=${encodeURIComponent(nvrId)}`);
  if (!res.ok || !res.run) {
    showToast(`Снимки «${slotTitle}» за ${state.selectedDate} не найдены`);
    return;
  }
  const match = (res.run.cameras || []).find((c) => c.channel === cam.channel);
  if (!match) {
    showToast(`Камера CH ${cam.channel} отсутствует в папке «${slotTitle}»`);
    return;
  }
  updateModalContent(match, `${res.run.date} / ${slotTitle}`);
}

async function loadState(preserveSelection = false) {
  const res = await api(`/api/state?nvr=${encodeURIComponent(state.activeNvr)}`);
  if (!res.ok) {
    showToast(res.error || "Ошибка загрузки состояния");
    return;
  }
  state.data = res;
  state.activeNvr = res.active_nvr || "all";
  if (!preserveSelection || !state.run) {
    state.run = res.run;
    state.selectedDate = res.run?.date || res.dates?.[0]?.date || "";
    state.selectedSlot = res.run?.slot || "evening";
  }
  renderNvrTabs();
  renderDateSelect();
  document.querySelectorAll("[data-slot]").forEach((b) => {
    b.classList.toggle("active", b.dataset.slot === state.selectedSlot);
  });
  renderTopbar();
  if (state.section === "live") {
    renderLiveGrid();
    scheduleLiveTick(400);
  } else if (state.section === "archive") {
    openArchiveSection();
  } else {
    renderSnapGrid();
  }
  loadRecordingStatus(false);
}

/* ---------------- VIDEO ARCHIVE PLAYBACK (ZERO-FREEZE) ---------------- */
const _RU_MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const _RU_MONTHS_SHORT = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];

function localIsoToday() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function fmtSecHms(totalSec) {
  const s = Math.max(0, Math.min(86399, Math.floor(totalSec || 0)));
  const hh = String(Math.floor(s / 3600)).padStart(2, "0");
  const mm = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

function fmtDurationRu(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}ч ${String(m).padStart(2, "0")}м`;
  if (m > 0) return `${m}м ${String(r).padStart(2, "0")}с`;
  return `${r}с`;
}

function setArchHud(badgeText, stateClass = "") {
  const b = $("archPlayBadge");
  if (b) {
    b.textContent = badgeText;
    b.className = `arch-inline-badge mono ${stateClass}`.trim();
  }
}

function getArchTimelineWindow() {
  const span = Math.max(3600, Math.min(86400, (state.archZoomHours || 24) * 3600));
  if (span >= 86400) return { start: 0, end: 86400, span: 86400 };
  const center = state.archCurrentSec || 43200;
  let start = Math.round(center - span / 2);
  if (start < 0) start = 0;
  if (start + span > 86400) start = 86400 - span;
  return { start, end: start + span, span };
}

function updateArchPlayheadUI() {
  const ph = $("archPlayhead");
  const tb = $("archTimeBadge");
  if (tb) {
    tb.textContent = state.archDate ? `${state.archDate} ${fmtSecHms(state.archCurrentSec)}` : "--:--:--";
  }
  if (ph) {
    const win = getArchTimelineWindow();
    if (state.archCurrentSec >= win.start && state.archCurrentSec <= win.end) {
      const pct = Math.max(0, Math.min(100, ((state.archCurrentSec - win.start) / win.span) * 100));
      ph.style.left = `${pct}%`;
      ph.classList.remove("hidden");
    } else {
      ph.classList.add("hidden");
    }
  }
  const pp = $("btnArchPlayPause");
  if (pp) pp.textContent = state.archPlaying ? "⏸ Пауза" : "▶ Играть";
}

function stopArchivePlayback(notifyServer = true) {
  state.archPlayGen += 1;
  if (state.archSwitchTimer) {
    clearTimeout(state.archSwitchTimer);
    state.archSwitchTimer = null;
  }
  if (state.archDemoTimer) {
    clearInterval(state.archDemoTimer);
    state.archDemoTimer = null;
  }
  if (state.archAbortCtrl) {
    try { state.archAbortCtrl.abort(); } catch {}
    state.archAbortCtrl = null;
  }
  for (const dec of state.archDecoders.values()) {
    try { if (dec && dec.state !== "closed") dec.close(); } catch {}
  }
  state.archDecoders.clear();
  state.archPlaying = false;
  updateArchPlayheadUI();
  if (notifyServer && !state.data?.demo_mode) {
    fetch("/api/archive/stop", { method: "POST", body: "{}", keepalive: true }).catch(() => {});
  }
}

function getSelectedArchCam() {
  const cams = state.run?.cameras || [];
  if (!cams.length) return null;
  const parts = String(state.archCamKey || "").split(":");
  if (parts.length === 2) {
    const found = cams.find((c) => (c.nvr_id || state.activeNvr || "nvr-1") === parts[0] && String(c.channel) === parts[1]);
    if (found) return found;
  }
  return cams[0];
}

function getVisibleArchCams() {
  const cams = state.run?.cameras || [];
  if (!cams.length) return [];
  if (state.archGridCols === 1) {
    const sel = getSelectedArchCam();
    return sel ? [sel] : [cams[0]];
  }
  const perPage = state.archGridCols === 3 ? 9 : 4;
  const maxPage = Math.max(0, Math.ceil(cams.length / perPage) - 1);
  if (state.archPage > maxPage) state.archPage = maxPage;
  if (state.archPage < 0) state.archPage = 0;
  return cams.slice(state.archPage * perPage, state.archPage * perPage + perPage);
}

function getArchCamData(cam) {
  if (!cam) return null;
  const nid = cam.nvr_id || state.activeNvr || "nvr-1";
  const key = `${nid}:${cam.channel}`;
  return state.archGridData?.per_key?.[key] || null;
}

function renderArchCamSelect() {
  const sel = $("archCamSelect");
  if (!sel) return;
  const cams = state.run?.cameras || [];
  sel.innerHTML = "";
  if (!cams.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "Нет камер";
    sel.appendChild(opt);
    state.archCamKey = "";
    return;
  }
  const multiNvr = (state.data?.nvrs || []).length > 1 && state.activeNvr === "all";
  let matched = false;
  for (const c of cams) {
    const nid = c.nvr_id || state.activeNvr || "nvr-1";
    const key = `${nid}:${c.channel}`;
    const rInfo = recInfoForKey(key);
    const recMark = rInfo?.status === "recording" ? " [REC]" : rInfo?.online_not_recording ? " [НЕТ ЗАП.]" : "";
    const opt = document.createElement("option");
    opt.value = key;
    const prefix = multiNvr && c.nvr_name ? `${c.nvr_name} · ` : "";
    opt.textContent = `${prefix}CH ${String(c.channel).padStart(2, "0")} ${c.name}${recMark}`;
    if (key === state.archCamKey) matched = true;
    sel.appendChild(opt);
  }
  if (!matched) {
    const c0 = cams[0];
    state.archCamKey = `${c0.nvr_id || state.activeNvr || "nvr-1"}:${c0.channel}`;
  }
  sel.value = state.archCamKey;
}

function renderArchDatesStrip() {
  const label = $("archMonthLabel");
  if (label) label.textContent = `${_RU_MONTHS[(state.archMonth - 1) % 12]} ${state.archYear}`;
  const strip = $("archDatesStrip");
  if (!strip) return;
  strip.innerHTML = "";
  const dates = state.archDates || [];
  if (!dates.length) {
    const empty = document.createElement("span");
    empty.className = "mono muted small-note";
    empty.textContent = "За этот месяц записей в архиве не найдено";
    strip.appendChild(empty);
    return;
  }
  for (const item of dates) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `arch-date-chip ${item.date === state.archDate ? "active" : ""}`;
    const mIdx = Number(item.date.slice(5, 7)) - 1;
    const dayNum = Number(item.date.slice(8, 10));
    btn.innerHTML = `<span class="dot dot-ok"></span><span>${dayNum} ${_RU_MONTHS_SHORT[mIdx] || ""}</span>`;
    btn.title = `Открыть записи архива за ${item.date}`;
    btn.addEventListener("click", () => selectArchDate(item.date));
    strip.appendChild(btn);
  }
}

async function loadArchiveDates(forceRefresh = false) {
  const cam = getSelectedArchCam();
  if (!cam) return;
  if (state.archDatesAbort) {
    try { state.archDatesAbort.abort(); } catch {}
  }
  const ctrl = new AbortController();
  state.archDatesAbort = ctrl;
  const nid = cam.nvr_id || state.activeNvr || "nvr-1";
  const label = $("archMonthLabel");
  if (label) label.textContent = `${_RU_MONTHS[(state.archMonth - 1) % 12]} ${state.archYear}`;
  try {
    const url = `/api/archive/dates?nvr=${encodeURIComponent(nid)}&channel=${cam.channel}&year=${state.archYear}&month=${state.archMonth}&refresh=${forceRefresh ? 1 : 0}`;
    const res = await fetch(url, { signal: ctrl.signal, cache: "no-store" });
    const data = await res.json();
    if (ctrl.signal.aborted) return;
    state.archDates = data.dates || [];
    renderArchDatesStrip();
  } catch (err) {
    if (err?.name !== "AbortError") {
      state.archDates = [];
      renderArchDatesStrip();
    }
  }
}

function updateArchPageNavUI() {
  const cams = state.run?.cameras || [];
  const nav = $("archPageNav");
  const lbl = $("archPageLabel");
  if (!nav || !lbl) return;
  if (state.archGridCols === 1) {
    nav.classList.add("hidden");
    return;
  }
  const perPage = state.archGridCols === 3 ? 9 : 4;
  const totalPages = Math.max(1, Math.ceil(cams.length / perPage));
  nav.classList.toggle("hidden", totalPages <= 1);
  lbl.textContent = `${state.archPage + 1}/${totalPages}`;
}

function renderArchGridTiles() {
  const grid = $("archGrid");
  if (!grid) return;
  grid.className = `arch-grid cols-${state.archGridCols}`;
  updateArchPageNavUI();

  const visCams = getVisibleArchCams();
  grid.innerHTML = "";
  if (!visCams.length) {
    grid.innerHTML = `<div class="muted mono" style="padding:28px 8px;">Камеры не найдены.</div>`;
    return;
  }

  for (const cam of visCams) {
    const nid = cam.nvr_id || state.activeNvr || "nvr-1";
    const key = `${nid}:${cam.channel}`;
    const cData = getArchCamData(cam);
    const hasRec = Boolean(cData && (cData.count || 0) > 0);
    const isSel = key === state.archCamKey;

    const tile = document.createElement("div");
    tile.className = `arch-tile ${isSel && state.archGridCols > 1 ? "is-selected" : ""}`.trim();
    tile.dataset.archTileKey = key;

    if (cam.image_url) {
      const img = document.createElement("img");
      img.className = "arch-preview-img";
      img.src = `${cam.image_url}?t=${encodeURIComponent(state.run?.timestamp || Date.now())}`;
      img.alt = cam.name;
      tile.appendChild(img);
    }

    const cvs = document.createElement("canvas");
    cvs.className = "arch-canvas hidden";
    cvs.dataset.archCanvasKey = key;
    tile.appendChild(cvs);

    const badge = document.createElement("span");
    badge.className = `arch-tile-badge ${cData ? (hasRec ? "has-rec" : "no-rec") : ""}`.trim();
    badge.dataset.archBadgeKey = key;
    if (!cData) {
      badge.textContent = "Поиск...";
    } else if (hasRec) {
      const modeLbl = cData.has_timing ? "24/7" : "Движение";
      badge.textContent = `${modeLbl} · ${fmtDurationRu(cData.total_duration_sec)}`;
    } else {
      badge.textContent = "Нет записей";
    }
    tile.appendChild(badge);

    const msgBox = document.createElement("div");
    msgBox.className = "arch-tile-msg mono hidden";
    msgBox.dataset.archMsgKey = key;
    tile.appendChild(msgBox);

    const scrim = document.createElement("div");
    scrim.className = "arch-tile-scrim";
    scrim.innerHTML = `
      <div class="arch-tile-title">
        <span class="cam-ch">CH ${String(cam.channel).padStart(2, "0")}</span>
        <span class="cam-name"></span>
      </div>
      <span class="arch-tile-status" data-arch-status-key="${key}">${hasRec ? "Готов" : (cData ? "Нет записи" : "...")}</span>
    `;
    scrim.querySelector(".cam-name").textContent = cam.name;
    tile.appendChild(scrim);

    // Click tile: in grid mode -> zoom into 1x1 keeping current time; in 1x1 -> toggle play/pause
    tile.addEventListener("click", () => {
      if (state.archGridCols > 1) {
        state.archCamKey = key;
        if ($("archCamSelect")) $("archCamSelect").value = key;
        setArchGridCols(1, true);
      }
    });

    grid.appendChild(tile);
  }
}

function setTileState(key, statusText, statusCls = "", overlayMsg = "") {
  const stEl = document.querySelector(`[data-arch-status-key="${key}"]`);
  if (stEl) {
    stEl.textContent = statusText;
    stEl.className = `arch-tile-status ${statusCls}`.trim();
  }
  const msgEl = document.querySelector(`[data-arch-msg-key="${key}"]`);
  if (msgEl) {
    if (overlayMsg) {
      msgEl.textContent = overlayMsg;
      msgEl.classList.remove("hidden");
    } else {
      msgEl.classList.add("hidden");
    }
  }
}

function getActiveTimelineBarsAndSegments() {
  const visCams = getVisibleArchCams();
  if (state.archGridCols === 1 && visCams.length === 1) {
    const cData = getArchCamData(visCams[0]);
    const segs = cData?.segments || [];
    const bars = cData?.merged_bars || [];
    return { bars, segs, hasTiming: Boolean(cData?.has_timing), hasMotion: Boolean(cData?.has_motion) };
  }
  // Multi-camera grid: combine continuous bars across visible cameras on this page
  const allBars = [];
  const allSegs = [];
  let hasTiming = false;
  let hasMotion = false;
  for (const c of visCams) {
    const cd = getArchCamData(c);
    if (!cd) continue;
    if (cd.has_timing) hasTiming = true;
    if (cd.has_motion) hasMotion = true;
    for (const s of (cd.segments || [])) allSegs.push({ ...s, _camLabel: `CH ${String(c.channel).padStart(2, "0")}` });
    for (const b of (cd.merged_bars || [])) allBars.push(b);
  }
  allSegs.sort((a, b) => a.start_sec - b.start_sec);
  // Merge overlapping bars from all visible cameras into ONE unified continuous ribbon
  const sortedB = [...allBars].sort((a, b) => a.start_sec - b.start_sec);
  const unified = [];
  for (const b of sortedB) {
    if (unified.length && b.start_sec <= unified[unified.length - 1].end_sec + 20) {
      unified[unified.length - 1].end_sec = Math.max(unified[unified.length - 1].end_sec, b.end_sec);
      if (b.record_type === "timing") unified[unified.length - 1].record_type = "timing";
    } else {
      unified.push({ start_sec: b.start_sec, end_sec: b.end_sec, record_type: b.record_type || "timing" });
    }
  }
  return { bars: unified, segs: allSegs, hasTiming, hasMotion };
}

function renderArchTimelineAndList() {
  const { bars, segs, hasTiming, hasMotion } = getActiveTimelineBarsAndSegments();
  state.archMergedBars = bars;
  state.archSegments = segs;

  const cntEl = $("archSegCount");
  if (cntEl) cntEl.textContent = String(segs.length);

  const hintEl = $("archModeHint");
  if (hintEl) {
    if (!segs.length) {
      hintEl.textContent = `За ${state.archDate || "эту дату"} записей нет`;
    } else if (hasTiming) {
      hintEl.textContent = "Непрерывная лента (кликните по любому времени)";
    } else if (hasMotion) {
      hintEl.textContent = `На NVR включена запись по движению (${segs.length} событий)`;
    } else {
      hintEl.textContent = `${segs.length} записей за день`;
    }
  }

  // Render zoomed continuous timeline bars & tick labels
  const win = getArchTimelineWindow();
  const tlBox = $("archTimelineSegs");
  if (tlBox) {
    tlBox.innerHTML = "";
    for (const b of bars) {
      if (b.end_sec < win.start || b.start_sec > win.end) continue;
      const cs = Math.max(win.start, b.start_sec);
      const ce = Math.min(win.end, b.end_sec);
      const leftPct = ((cs - win.start) / win.span) * 100;
      const widthPct = Math.max(0.35, ((ce - cs) / win.span) * 100);
      const div = document.createElement("div");
      div.className = `arch-tl-seg type-${b.record_type || "timing"}`.trim();
      div.style.left = `${leftPct}%`;
      div.style.width = `${Math.min(100 - leftPct, widthPct)}%`;
      tlBox.appendChild(div);
    }
  }
  const ticksEl = $("archTimelineTicks");
  if (ticksEl) {
    ticksEl.innerHTML = "";
    for (let i = 0; i <= 6; i++) {
      const sec = Math.round(win.start + (win.span * i) / 6);
      const sp = document.createElement("span");
      sp.textContent = sec >= 86400 ? "24:00" : fmtSecHms(sec).slice(0, 5);
      ticksEl.appendChild(sp);
    }
  }
  updateArchPlayheadUI();

  // Render optional collapsible events/segments list
  const listBox = $("archSegList");
  if (listBox) {
    listBox.innerHTML = "";
    if (!segs.length) {
      listBox.innerHTML = `<div class="muted mono small-note" style="padding:16px 8px;">Записей за ${state.archDate || "выбранную дату"} не найдено.</div>`;
      return;
    }
    const ordered = [...segs].reverse().slice(0, 120);
    for (const seg of ordered) {
      const btn = document.createElement("button");
      btn.type = "button";
      const active = state.archActiveSeg && state.archActiveSeg.id === seg.id;
      btn.className = `arch-seg-item ${active ? "active" : ""}`;
      btn.dataset.segId = seg.id;
      const szTxt = seg.size_mb ? `${seg.size_mb} МБ` : "";
      const camPrefix = seg._camLabel ? `${seg._camLabel} · ` : "";
      btn.innerHTML = `
        <div class="arch-seg-top">
          <span class="mono">${camPrefix}${seg.start_hms} — ${seg.end_hms}</span>
          <span class="arch-type-pill type-${seg.record_type || "timing"}">${seg.record_label || "Запись"}</span>
        </div>
        <div class="arch-seg-meta mono">
          <span>${fmtDurationRu(seg.duration_sec)}</span>
          <span>${szTxt}</span>
        </div>
      `;
      btn.addEventListener("click", () => {
        state.archActiveSeg = seg;
        playArchiveAt(seg.start_sec);
      });
      listBox.appendChild(btn);
    }
  }
}

async function loadArchiveGridData(forceRefresh = false) {
  if (!state.archDate) return;
  stopArchivePlayback(true);
  renderArchGridTiles();

  const cacheKey = `${state.activeNvr}:${state.archDate}`;
  if (!forceRefresh && state.archGridCache.has(cacheKey)) {
    const cached = state.archGridCache.get(cacheKey);
    state.archGridData = cached;
    state.archShiftsByNvr = cached.shifts_by_nvr || {};
    _applyLoadedArchiveGrid();
    return;
  }

  if (state.archListAbort) {
    try { state.archListAbort.abort(); } catch {}
  }
  const ctrl = new AbortController();
  state.archListAbort = ctrl;
  $("archSummaryText").textContent = `Загружаю архив всех камер за ${state.archDate}...`;
  setArchHud("Поиск...", "");

  try {
    const url = `/api/archive/grid-summary?nvr=${encodeURIComponent(state.activeNvr)}&date=${encodeURIComponent(state.archDate)}&refresh=${forceRefresh ? 1 : 0}`;
    const res = await fetch(url, { signal: ctrl.signal, cache: "no-store" });
    const data = await res.json();
    if (ctrl.signal.aborted) return;
    if (!data.ok && !Object.keys(data.per_key || {}).length) {
      state.archGridData = null;
      $("archSummaryText").textContent = data.error || "Ошибка чтения архива";
      renderArchGridTiles();
      renderArchTimelineAndList();
      setArchHud("Ошибка", "is-err");
      return;
    }
    state.archGridCache.set(cacheKey, data);
    state.archGridData = data;
    state.archShiftsByNvr = data.shifts_by_nvr || {};
    _applyLoadedArchiveGrid();
  } catch (err) {
    if (err?.name !== "AbortError") {
      state.archGridData = null;
      renderArchGridTiles();
      renderArchTimelineAndList();
      setArchHud("Ошибка", "is-err");
    }
  }
}

function updateArchSummaryText() {
  const el = $("archSummaryText");
  if (!el) return;
  const bars = state.archMergedBars || [];
  const visCams = getVisibleArchCams();
  const withRec = visCams.filter((c) => (getArchCamData(c)?.count || 0) > 0).length;
  if (!bars.length) {
    el.textContent = `За ${state.archDate || "выбранную дату"} записей в архиве не найдено`;
    return;
  }
  const totDur = bars.reduce((a, b) => a + Math.max(0, b.end_sec - b.start_sec), 0);
  if (state.archGridCols === 1 && visCams.length === 1) {
    const c = visCams[0];
    el.textContent = `CH ${String(c.channel).padStart(2, "0")} ${c.name} · покрытие ${fmtDurationRu(totDur)}`;
  } else {
    el.textContent = `Сетка ${state.archGridCols}×${state.archGridCols} (${withRec}/${visCams.length} с архивом) · покрытие ${fmtDurationRu(totDur)}`;
  }
}

function _applyLoadedArchiveGrid() {
  renderArchGridTiles();
  renderArchTimelineAndList();
  updateArchSummaryText();
  const bars = state.archMergedBars || [];

  if (!bars.length) {
    setArchHud("Нет записей", "is-err");
    return;
  }
  // Position playhead at the start of the most recent recorded block (ready to play in 1 click)
  const lastBar = bars[bars.length - 1];
  if (!state.archCurrentSec || state.archCurrentSec > 86399) {
    state.archCurrentSec = Math.max(lastBar.start_sec, lastBar.end_sec - 300);
  }
  setArchHud("Готов", "");
  updateArchPlayheadUI();
}

function setArchGridCols(cols, keepPlayingTime = false) {
  const wasPlaying = state.archPlaying;
  const savedSec = state.archCurrentSec;
  stopArchivePlayback(true);
  state.archGridCols = cols;
  document.querySelectorAll("[data-arch-grid]").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.archGrid) === cols);
  });
  if ($("archCamSelectWrap")) $("archCamSelectWrap").classList.toggle("hidden", cols !== 1);
  renderArchGridTiles();
  renderArchTimelineAndList();
  updateArchSummaryText();
  if (keepPlayingTime && (wasPlaying || savedSec > 0) && state.archMergedBars.length) {
    playArchiveAt(savedSec || state.archMergedBars[state.archMergedBars.length - 1].start_sec);
  }
}

function playArchiveAt(targetSec) {
  const visCams = getVisibleArchCams();
  if (!visCams.length) return;
  const sec = Math.max(0, Math.min(86397, Math.floor(targetSec || 0)));

  // Synchronous instant cancel of ALL previous grid streams & decoders -> ZERO FREEZE!
  stopArchivePlayback(false);
  const gen = state.archPlayGen;
  state.archCurrentSec = sec;
  state.archPlaying = true;
  if (state.archZoomHours < 24) renderArchTimelineAndList();
  updateArchPlayheadUI();
  setArchHud(`Буферизация ${state.archScale}×...`, "");

  // Light 100ms debounce when dragging timeline or clicking rapidly across events
  state.archSwitchTimer = setTimeout(() => {
    if (gen !== state.archPlayGen) return;
    _startArchiveMuxStream(gen, visCams, sec);
  }, 100);
}

async function _startArchiveMuxStream(gen, visCams, startSec) {
  if (gen !== state.archPlayGen || !visCams.length) return;

  // Demo mode synchronized grid playback
  if (state.data?.demo_mode) {
    for (const c of visCams) {
      const k = `${c.nvr_id || state.activeNvr || "nvr-1"}:${c.channel}`;
      setTileState(k, `● DEMO ${state.archScale}×`, "is-playing", "");
    }
    setArchHud(`● DEMO ${state.archScale}×`, "is-playing");
    state.archDemoTimer = setInterval(() => {
      if (gen !== state.archPlayGen || !state.archPlaying) {
        clearInterval(state.archDemoTimer);
        state.archDemoTimer = null;
        return;
      }
      state.archCurrentSec = Math.min(86399, state.archCurrentSec + state.archScale);
      if (state.archCurrentSec >= 86399) {
        state.archPlaying = false;
        clearInterval(state.archDemoTimer);
        state.archDemoTimer = null;
        setArchHud("Конец суток", "");
      }
      updateArchPlayheadUI();
    }, 1000);
    return;
  }

  if (!HAS_WEBCODECS) {
    state.archPlaying = false;
    updateArchPlayheadUI();
    setArchHud("Нет WebCodecs", "is-err");
    showToast("Браузер не поддерживает WebCodecs — используйте Chrome или «Скачать клип»");
    return;
  }

  // Filter to cameras that have recordings on this date (show clear "Нет записи" on empty tiles)
  const activeTargets = [];
  for (const cam of visCams) {
    const nid = cam.nvr_id || state.activeNvr || "nvr-1";
    const key = `${nid}:${cam.channel}`;
    const cData = getArchCamData(cam);
    if (cData && (cData.count || 0) === 0) {
      setTileState(key, "Нет записи", "is-err", "За эту дату записей нет");
      continue;
    }
    const cvs = document.querySelector(`[data-arch-canvas-key="${key}"]`);
    setTileState(key, "Буферизация...", "", "");
    activeTargets.push({ key, nid, channel: Number(cam.channel), cam, canvas: cvs });
  }

  if (!activeTargets.length) {
    state.archPlaying = false;
    updateArchPlayheadUI();
    setArchHud("Нет записей", "is-err");
    return;
  }

  const abortCtrl = new AbortController();
  state.archAbortCtrl = abortCtrl;
  const camsArg = activeTargets.map((t) => `${t.nid}:${t.channel}`).join(",");
  const shiftsArg = Object.entries(state.archShiftsByNvr || {}).map(([k, v]) => `${k}:${v}`).join(",");
  const playUrl =
    `/api/archive/play-mux?cams=${encodeURIComponent(camsArg)}&date=${encodeURIComponent(state.archDate)}` +
    `&start_sec=${startSec}&end_sec=86399&scale=${encodeURIComponent(state.archScale)}` +
    `&shifts=${encodeURIComponent(shiftsArg)}&t=${Date.now()}`;

  const isMulti = activeTargets.length > 1;
  const slots = activeTargets.map((t) => ({
    ...t,
    decoder: null,
    configured: false,
    configuring: false,
    gotKey: false,
    failed: false,
    useLengthPrefixed: false,
    isH265: false,
    lastCfgObj: null,
    pendingChunks: [],
    totalDecoded: 0,
    greenCount: 0,
    retriedSw: false,
    errCount: 0,
    eof: false,
  }));

  const failTile = (slot, reason) => {
    if (slot.failed || gen !== state.archPlayGen) return;
    slot.failed = true;
    try { if (slot.decoder && slot.decoder.state !== "closed") slot.decoder.close(); } catch {}
    slot.decoder = null;
    state.archDecoders.delete(slot.key);
    if (slot.canvas) slot.canvas.classList.add("hidden");
    setTileState(slot.key, "Недоступно", "is-err", reason);
  };

  const decodeTileChunk = (slot, isKey, tsMs, bytes) => {
    if (slot.failed || gen !== state.archPlayGen || !slot.configured || !slot.decoder || slot.decoder.state !== "configured") return;
    if (!slot.gotKey) {
      if (!isKey) return;
      slot.gotKey = true;
    }
    if (!isKey && slot.decoder.decodeQueueSize > 12) {
      slot.gotKey = false;
      return;
    }
    try {
      const dataBytes = slot.useLengthPrefixed ? annexBToLengthPrefixed(bytes, slot.isH265, true) : bytes;
      slot.decoder.decode(new EncodedVideoChunk({ type: isKey ? "key" : "delta", timestamp: tsMs * 1000, data: dataBytes }));
      const playedSec = Math.floor((tsMs / 1000) * state.archScale);
      const nextSec = Math.min(86399, startSec + playedSec);
      if (nextSec > state.archCurrentSec) {
        state.archCurrentSec = nextSec;
        updateArchPlayheadUI();
      }
    } catch {
      slot.gotKey = false;
    }
  };

  const configureTile = async (slot, cfgObj, forceSw = false) => {
    if (slot.failed || slot.configuring || gen !== state.archPlayGen || abortCtrl.signal.aborted) return;
    slot.configuring = true;
    slot.lastCfgObj = cfgObj;
    try {
      const rawCodec = (cfgObj.raw_codec || "h264").toLowerCase();
      const preferSwH264 = forceSw || (rawCodec !== "h265");
      const picked = await resolveWebCodecsConfig(cfgObj, preferSwH264, forceSw);
      if (!picked || gen !== state.archPlayGen || abortCtrl.signal.aborted) {
        failTile(
          slot,
          rawCodec === "h265"
            ? "Кодек H.265 не включён в Chrome на этом ПК — переключите камеру на H.264 в NVR или нажмите «Скачать клип»."
            : `Кодек ${rawCodec.toUpperCase()} не поддерживается браузером.`
        );
        return;
      }
      if (slot.decoder && slot.decoder.state !== "closed") {
        try { slot.decoder.close(); } catch {}
      }
      slot.useLengthPrefixed = picked.lengthPrefixed;
      slot.isH265 = picked.isH265;
      const dec = new VideoDecoder({
        output: (vframe) => {
          try {
            if (gen !== state.archPlayGen || abortCtrl.signal.aborted || !slot.canvas || !slot.canvas.isConnected) return;
            slot.totalDecoded += 1;
            const shouldProbe = slot.totalDecoded <= 12 || slot.greenCount > 0 || (slot.totalDecoded % 10 === 0);
            if (shouldProbe && isGreenCorruptFrame(vframe)) {
              slot.greenCount += 1;
              if (slot.greenCount === 3 && !slot.retriedSw && slot.lastCfgObj) {
                slot.retriedSw = true;
                slot.configured = false;
                slot.gotKey = false;
                const oldDec = slot.decoder;
                slot.decoder = null;
                setTimeout(() => {
                  try { if (oldDec && oldDec.state !== "closed") oldDec.close(); } catch {}
                  configureTile(slot, slot.lastCfgObj, true);
                }, 0);
              } else if (slot.greenCount >= 6) {
                setTimeout(() => failTile(slot, "Камера пишет в H.265+ Smart — переключите на H.264 в NVR или нажмите «Скачать клип»."), 0);
              }
              return;
            }
            slot.greenCount = 0;
            drawVideoFrameToCanvas(slot.canvas, vframe);
            slot.errCount = 0;
            setTileState(slot.key, `● PLAY ${state.archScale}×`, "is-playing", "");
            setArchHud(`● PLAY ${state.archScale}×`, "is-playing");
          } finally {
            vframe.close();
          }
        },
        error: () => {
          if (gen !== state.archPlayGen) return;
          slot.errCount += 1;
          slot.gotKey = false;
          if (slot.errCount >= 3) {
            failTile(slot, "Ошибка декодирования потока (попробуйте «Скачать клип» или переключите камеру на H.264).");
          } else {
            slot.configured = false;
            try { if (slot.decoder && slot.decoder.state !== "closed") slot.decoder.close(); } catch {}
            slot.decoder = null;
            configureTile(slot, cfgObj, true);
          }
        },
      });
      dec.configure(picked.cfg);
      slot.decoder = dec;
      state.archDecoders.set(slot.key, dec);
      slot.configured = true;
      slot.gotKey = false;
      if (slot.pendingChunks.length) {
        const queued = slot.pendingChunks.splice(0);
        for (const q of queued) decodeTileChunk(slot, q.isKey, q.tsMs, q.bytes);
      }
    } catch {
      failTile(slot, "Ошибка инициализации декодера.");
    } finally {
      slot.configuring = false;
    }
  };

  try {
    const resp = await fetch(playUrl, { signal: abortCtrl.signal, cache: "no-store" });
    if (gen !== state.archPlayGen) return;
    if (!resp.ok || !resp.body) {
      setArchHud(`HTTP ${resp.status}`, "is-err");
      state.archPlaying = false;
      updateArchPlayheadUI();
      return;
    }
    const reader = resp.body.getReader();
    let buf = new Uint8Array(0);

    while (gen === state.archPlayGen && !abortCtrl.signal.aborted) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || !value.byteLength) continue;

      const merged = new Uint8Array(buf.length + value.byteLength);
      merged.set(buf, 0);
      merged.set(value, buf.length);
      buf = merged;

      let off = 0;
      const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
      while (buf.length - off >= 12) {
        const msgType = buf[off];
        const camIdx = buf[off + 1];
        const flags = dv.getUint16(off + 2, false);
        const tsMs = dv.getUint32(off + 4, false);
        const plen = dv.getUint32(off + 8, false);
        if (buf.length - off < 12 + plen) break;
        const payload = buf.subarray(off + 12, off + 12 + plen);
        off += 12 + plen;

        const slot = slots[camIdx];
        if (!slot || slot.failed) continue;

        if (msgType === 1) {
          try {
            const cfgObj = JSON.parse(new TextDecoder().decode(payload));
            const same =
              slot.configured &&
              !slot.configuring &&
              slot.lastCfgObj &&
              slot.lastCfgObj.codec === cfgObj.codec &&
              slot.lastCfgObj.raw_codec === cfgObj.raw_codec &&
              (slot.lastCfgObj.sps_b64 || "") === (cfgObj.sps_b64 || "");
            if (!same) configureTile(slot, cfgObj);
          } catch {}
        } else if (msgType === 2) {
          const isKey = (flags & 1) !== 0;
          const copyBytes = payload.slice();
          if (slot.configuring || !slot.configured) {
            if (isKey) slot.pendingChunks = [{ isKey: true, tsMs, bytes: copyBytes }];
            else if (slot.pendingChunks.length > 0 && slot.pendingChunks.length < 24) slot.pendingChunks.push({ isKey: false, tsMs, bytes: copyBytes });
            else slot.pendingChunks = [];
            continue;
          }
          decodeTileChunk(slot, isKey, tsMs, copyBytes);
        } else if (msgType === 3) {
          const txt = new TextDecoder().decode(payload);
          const hint = txt.includes("453")
            ? "Лимит одновременных потоков NVR — выберите 2×2 или кликните камеру."
            : txt.includes("404") || txt.includes("timed out")
              ? "В это время нет записи на данном канале"
              : txt;
          failTile(slot, hint);
        } else if (msgType === 4) {
          slot.eof = true;
          setTileState(slot.key, "Конец записи", "", "");
        }
      }
      if (off > 0) buf = buf.slice(off);
    }

    if (gen === state.archPlayGen && !abortCtrl.signal.aborted) {
      // Seamless auto-jump to next recorded event if single camera finished a motion clip
      const nextBar = (state.archMergedBars || []).find((b) => b.start_sec > state.archCurrentSec + 2);
      const anyDecoded = slots.some((s) => s.totalDecoded > 0);
      if (anyDecoded && nextBar && !isMulti) {
        playArchiveAt(nextBar.start_sec);
        return;
      }
      state.archPlaying = false;
      updateArchPlayheadUI();
      setArchHud(anyDecoded ? "Завершено" : "Остановлено", anyDecoded ? "" : "is-err");
    }
  } catch (err) {
    if (err?.name !== "AbortError" && gen === state.archPlayGen) {
      state.archPlaying = false;
      updateArchPlayheadUI();
      setArchHud("Прервано", "is-err");
    }
  }
}

function selectArchDate(dateStr) {
  if (!dateStr) return;
  state.archDate = dateStr;
  state.archCurrentSec = 0;
  if ($("archDateInput")) $("archDateInput").value = dateStr;
  const y = Number(dateStr.slice(0, 4));
  const m = Number(dateStr.slice(5, 7));
  const monthChanged = y !== state.archYear || m !== state.archMonth;
  if (y && m) {
    state.archYear = y;
    state.archMonth = m;
  }
  renderArchDatesStrip();
  if (monthChanged) loadArchiveDates(false);
  loadArchiveGridData(false);
}

function shiftArchDateByDays(deltaDays) {
  const base = state.archDate ? new Date(`${state.archDate}T12:00:00`) : new Date();
  base.setDate(base.getDate() + deltaDays);
  const iso = `${base.getFullYear()}-${String(base.getMonth() + 1).padStart(2, "0")}-${String(base.getDate()).padStart(2, "0")}`;
  selectArchDate(iso);
}

function seekArchiveBySeconds(deltaSec) {
  const target = Math.max(0, Math.min(86397, (state.archCurrentSec || 0) + deltaSec));
  jumpArchiveToDaySecond(target);
}

function jumpArchiveToDaySecond(targetSec) {
  const bars = state.archMergedBars || [];
  if (!bars.length) {
    showToast("За эту дату записей нет");
    return;
  }
  let sec = Math.max(0, Math.min(86397, Math.floor(targetSec)));
  const inside = bars.find((b) => sec >= b.start_sec && sec <= b.end_sec);
  if (!inside) {
    const next = bars.find((b) => b.start_sec >= sec) || bars[bars.length - 1];
    sec = next.start_sec;
  }
  playArchiveAt(sec);
}

function openArchiveSection() {
  if (!state.archDate) {
    state.archDate = localIsoToday();
    state.archYear = Number(state.archDate.slice(0, 4));
    state.archMonth = Number(state.archDate.slice(5, 7));
  }
  if ($("archDateInput")) $("archDateInput").value = state.archDate;
  if ($("archCamSelectWrap")) $("archCamSelectWrap").classList.toggle("hidden", state.archGridCols !== 1);
  renderArchCamSelect();
  loadArchiveDates(false);
  loadArchiveGridData(false);
}

async function loadRun(dateStr, slotStr) {
  if (!dateStr) return;
  const res = await api(`/api/run?date=${encodeURIComponent(dateStr)}&slot=${encodeURIComponent(slotStr)}&nvr=${encodeURIComponent(state.activeNvr)}`);
  if (!res.ok) {
    showToast(res.error || `Нет снимков за ${dateStr} (${slotStr})`);
    return;
  }
  state.run = res.run;
  state.selectedDate = dateStr;
  state.selectedSlot = slotStr;
  renderTopbar();
  renderSnapGrid();
}

function renderFormattedText(container, text) {
  const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  const lines = String(text || "").split("\n");
  lines.forEach((line, idx) => {
    if (idx > 0) container.appendChild(document.createElement("br"));
    let last = 0;
    for (const m of line.matchAll(tokenRe)) {
      if (m.index > last) container.appendChild(document.createTextNode(line.slice(last, m.index)));
      const tok = m[0];
      if (tok.startsWith("**") && tok.endsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = tok.slice(2, -2);
        container.appendChild(strong);
      } else if (tok.startsWith("`") && tok.endsWith("`")) {
        const code = document.createElement("code");
        code.className = "mono";
        code.textContent = tok.slice(1, -1);
        container.appendChild(code);
      }
      last = m.index + tok.length;
    }
    if (last < line.length) container.appendChild(document.createTextNode(line.slice(last)));
  });
}

function appendChatMessage(role, text, tools = []) {
  const box = $("chatMessages");
  const el = document.createElement("div");
  el.className = `msg msg-${role}`;
  if (tools.length) {
    const tRow = document.createElement("div");
    tRow.className = "msg-tools";
    for (const t of tools) {
      const b = document.createElement("span");
      b.className = "tool-badge";
      b.textContent = t.summary || t.name;
      tRow.appendChild(b);
    }
    el.appendChild(tRow);
  }
  const body = document.createElement("div");
  body.className = "msg-body";
  if (role === "assistant") renderFormattedText(body, text);
  else body.textContent = text;
  el.appendChild(body);
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
  return el;
}

async function sendChat(text) {
  const msg = text.trim();
  if (!msg) return;
  if (!state.aiOpen) {
    state.aiOpen = true;
    applyAiDrawerState();
  }
  appendChatMessage("user", msg);
  $("chatInput").value = "";
  $("btnSendChat").disabled = true;

  const pending = appendChatMessage("assistant", "Проверяю и формирую ответ...");
  const res = await api("/api/chat", {
    method: "POST",
    body: JSON.stringify({ message: msg, history: state.chatHistory }),
  });
  pending.remove();
  $("btnSendChat").disabled = false;

  const reply = res.reply || res.error || "Нет ответа.";
  appendChatMessage("assistant", reply, res.tool_calls || []);
  state.chatHistory.push({ role: "user", content: msg }, { role: "assistant", content: reply });
  if (state.chatHistory.length > 16) state.chatHistory = state.chatHistory.slice(-16);
}

/* Settings & Multi-NVR Management */
function showNvrEditor(existing = null) {
  $("nvrForm").classList.remove("hidden");
  $("nvrFormMsg").textContent = "";
  if (existing) {
    $("nvrFormTitle").textContent = `Редактирование: ${existing.name}`;
    $("nvrEditId").value = existing.id;
    $("nvrName").value = existing.name || "";
    $("nvrHost").value = existing.host || "";
    $("nvrUser").value = existing.username || "admin";
    $("nvrPass").value = existing.password_set ? "***" : "";
    $("nvrPort").value = existing.port ?? 80;
    $("nvrRtspPort").value = existing.rtsp_port ?? 554;
    $("nvrStream").value = existing.snapshot_stream || "main";
    $("nvrHttps").checked = !!existing.use_https;
  } else {
    const realCount = Array.isArray(state.configuredNvrs) ? state.configuredNvrs.length : 0;
    const nextNum = realCount + 1;
    $("nvrFormTitle").textContent = `Новый регистратор #${nextNum}`;
    $("nvrEditId").value = "";
    $("nvrName").value = `Регистратор ${nextNum}`;
    $("nvrHost").value = "";
    $("nvrUser").value = "admin";
    $("nvrPass").value = "";
    $("nvrPort").value = 80;
    $("nvrRtspPort").value = 554;
    $("nvrStream").value = "main";
    $("nvrHttps").checked = false;
  }
  $("nvrHost").focus();
}

function renderSettingsNvrList(nvrs) {
  const box = $("nvrListBox");
  box.innerHTML = "";
  if (!nvrs.length) {
    box.innerHTML = `<div class="muted small-note">Пока нет ни одного регистратора. Нажмите «+ Добавить NVR».</div>`;
    return;
  }
  for (const n of nvrs) {
    const row = document.createElement("div");
    row.className = "nvr-row-card";
    row.innerHTML = `
      <div class="nvr-row-info">
        <span class="nvr-row-name"></span>
        <span class="nvr-row-sub mono">${n.use_https ? "https" : "http"}://${n.host}:${n.port} · ${n.username}</span>
      </div>
      <div class="btn-row">
        <button class="btn btn-xs btn-ghost" data-act="edit" type="button">Изм.</button>
        <button class="btn btn-xs btn-ghost" data-act="ie" type="button">IE</button>
        <button class="btn btn-xs btn-danger" data-act="del" type="button">Удалить</button>
      </div>
    `;
    row.querySelector(".nvr-row-name").textContent = n.name;
    row.querySelector('[data-act="edit"]').addEventListener("click", () => showNvrEditor(n));
    row.querySelector('[data-act="ie"]').addEventListener("click", async () => {
      const r = await api("/api/open-ie", { method: "POST", body: JSON.stringify({ nvr_id: n.id }) });
      showToast(r.ok ? `Открыто в IE: ${r.url}` : r.error || "Ошибка IE");
    });
    row.querySelector('[data-act="del"]').addEventListener("click", async () => {
      if (!confirm(`Удалить регистратор «${n.name}» (${n.host}) из списка?`)) return;
      const r = await api("/api/nvrs/delete", { method: "POST", body: JSON.stringify({ id: n.id }) });
      if (r.ok) {
        showToast(`Регистратор «${n.name}» удалён`);
        state.activeNvr = "all";
        await loadState(false);
        await openSettings(false);
      }
    });
    box.appendChild(row);
  }
}

async function openSettings(openAddForm = false) {
  const res = await api("/api/config");
  if (!res.ok) {
    showToast(res.error || "Не удалось загрузить настройки");
    return;
  }
  const cfg = res.config;
  state.configuredNvrs = cfg.nvrs || [];
  renderSettingsNvrList(state.configuredNvrs);
  if (openAddForm || !(cfg.nvrs || []).length) {
    showNvrEditor(null);
  } else {
    $("nvrForm").classList.add("hidden");
  }

  $("cfgMorning").value = cfg.schedule?.morning || "08:30";
  $("cfgEvening").value = cfg.schedule?.evening || "20:30";

  const prov = cfg.llm?.provider || "ollama";
  $("cfgProvider").value = prov;
  $("openaiFields").classList.toggle("hidden", prov !== "openai");
  $("cfgApiBase").value = cfg.llm?.api_base || "";
  $("cfgApiKey").value = cfg.llm?.api_key_set ? "***" : "";

  const dl = $("cfgModelList");
  dl.innerHTML = "";
  const models = state.data?.llm?.available_models || [];
  const curModel = cfg.llm?.model || "huihui_ai/qwen3-abliterated:8b";
  for (const m of (models.includes(curModel) ? models : [curModel, ...models])) {
    const opt = document.createElement("option");
    opt.value = m;
    dl.appendChild(opt);
  }
  $("cfgModel").value = curModel;

  const tasks = state.data?.schedule?.tasks || {};
  $("schedStatusBox").textContent = Object.entries(tasks)
    .map(([k, v]) => `${k}: ${v.installed ? `активна (след: ${v.next_run || "-"})` : "не установлена"}`)
    .join(" | ");
  $("settingsMsg").textContent = "";
  $("settingsDrawer").classList.remove("hidden");
}

function wireEvents() {
  document.querySelectorAll("[data-section]").forEach((btn) => {
    btn.addEventListener("click", () => switchSection(btn.dataset.section));
  });

  $("btnToggleAi").addEventListener("click", () => {
    state.aiOpen = !state.aiOpen;
    applyAiDrawerState();
  });
  $("btnCloseAi").addEventListener("click", () => {
    state.aiOpen = false;
    applyAiDrawerState();
  });

  $("btnLivePause").addEventListener("click", () => {
    state.liveRunning = !state.liveRunning;
    $("btnLivePause").classList.toggle("is-active", state.liveRunning);
    $("btnLivePause").innerHTML = `<span class="dot dot-live"></span>${state.liveRunning ? "Пауза" : "Старт"}`;
    $("liveStateText").textContent = state.liveRunning
      ? "Живое обновление · фото сохраняются в папку даты"
      : "Живой поток на паузе";
    if (state.liveRunning) scheduleLiveTick(150);
    else clearLiveTimer();
  });

  document.querySelectorAll("[data-liveq]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.liveQuality = btn.dataset.liveq;
      document.querySelectorAll("[data-liveq]").forEach((b) => b.classList.toggle("active", b === btn));
      $("btnLiveQuality").textContent = state.liveQuality.toUpperCase();
      renderLiveGrid();
      if (state.section === "live" && state.liveRunning) scheduleLiveTick(50);
    });
  });

  document.querySelectorAll("[data-lfilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.liveFilter = btn.dataset.lfilter;
      document.querySelectorAll("[data-lfilter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderLiveGrid();
    });
  });

  document.querySelectorAll("[data-sfilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.snapFilter = btn.dataset.sfilter;
      document.querySelectorAll("[data-sfilter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderSnapGrid();
    });
  });

  document.querySelectorAll("[data-cols]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.cols = Number(btn.dataset.cols) || 3;
      document.querySelectorAll("[data-cols]").forEach((b) => b.classList.toggle("active", Number(b.dataset.cols) === state.cols));
      renderLiveGrid();
      renderSnapGrid();
    });
  });

  document.querySelectorAll("[data-slot]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("[data-slot]").forEach((b) => b.classList.toggle("active", b === btn));
      loadRun($("dateSelect").value, btn.dataset.slot);
    });
  });

  $("dateSelect").addEventListener("change", (e) => loadRun(e.target.value, state.selectedSlot));

  document.querySelectorAll("[data-close]").forEach((el) => {
    el.addEventListener("click", () => {
      if (el.dataset.close === "camModal") closeCamModal();
      else $(el.dataset.close).classList.add("hidden");
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("camModal").classList.contains("hidden")) closeCamModal();
  });

  document.querySelectorAll("#modalCompareGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchModalSlot(btn.dataset.mslot));
  });

  $("btnLiveQuality").addEventListener("click", () => {
    state.liveQuality = state.liveQuality === "sub" ? "main" : "sub";
    $("btnLiveQuality").textContent = state.liveQuality === "main" ? "Поток: HD" : "Поток: SUB";
    if (state.modalSlot === "live") switchModalSlot("live");
  });

  $("btnCaptureAll").addEventListener("click", async () => {
    $("btnCaptureAll").disabled = true;
    showToast("Снимаю кадры со всех камер...");
    const res = await api("/api/capture", {
      method: "POST",
      body: JSON.stringify({ nvr_id: state.activeNvr }),
    });
    $("btnCaptureAll").disabled = false;
    if (!res.ok) {
      showToast(res.error || "Ошибка снимка");
      return;
    }
    const folder = res.slot_folder || slotLabelRu(res.slot);
    showToast(`Сохранено в ${res.date}/${folder}: OK ${res.summary?.ok || 0}, Проблем ${(res.summary?.warning || 0) + (res.summary?.offline || 0)}`);
    await loadState(false);
  });

  $("btnSettings").addEventListener("click", () => openSettings(false));
  $("btnAddNvrQuick").addEventListener("click", () => openSettings(true));
  $("btnBannerAddNvr").addEventListener("click", () => openSettings(true));
  $("btnNewNvrForm").addEventListener("click", () => showNvrEditor(null));
  $("btnCancelNvr").addEventListener("click", () => $("nvrForm").classList.add("hidden"));

  $("btnOpenIe").addEventListener("click", async () => {
    const res = await api("/api/open-ie", { method: "POST", body: JSON.stringify({ nvr_id: state.activeNvr }) });
    showToast(res.ok ? `Открыто в Internet Explorer: ${res.url}` : res.error || "Не удалось открыть IE");
  });

  $("btnProbePorts").addEventListener("click", async () => {
    const host = $("nvrHost").value.trim();
    if (!host) {
      $("nvrFormMsg").textContent = "Сначала введите IP регистратора.";
      return;
    }
    $("nvrFormMsg").textContent = `Сканирую порты на ${host}...`;
    const r = await api("/api/nvrs/probe", { method: "POST", body: JSON.stringify({ host }) });
    const openP = Object.entries(r.ports || {}).filter(([, v]) => v).map(([k]) => k);
    if (openP.length) {
      $("nvrHttps").checked = !!r.recommended?.use_https;
      $("nvrPort").value = r.recommended?.port ?? 80;
      $("nvrFormMsg").textContent = `Открыты порты: ${openP.join(", ")} (подставлено ${r.recommended?.use_https ? "HTTPS" : "HTTP"}:${r.recommended?.port})`;
    } else {
      $("nvrFormMsg").textContent = "Стандартные порты (80/443/554/8000) не ответили — проверьте IP и сеть.";
    }
  });

  $("nvrHttps").addEventListener("change", () => {
    const p = Number($("nvrPort").value) || 80;
    if ($("nvrHttps").checked && p === 80) $("nvrPort").value = 443;
    if (!$("nvrHttps").checked && p === 443) $("nvrPort").value = 80;
  });

  $("nvrForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      id: $("nvrEditId").value.trim() || undefined,
      name: $("nvrName").value.trim(),
      host: $("nvrHost").value.trim(),
      username: $("nvrUser").value.trim() || "admin",
      password: $("nvrPass").value,
      port: Number($("nvrPort").value) || 80,
      rtsp_port: Number($("nvrRtspPort").value) || 554,
      snapshot_stream: $("nvrStream").value,
      use_https: $("nvrHttps").checked,
      test_connection: true,
    };
    $("nvrFormMsg").textContent = "Сохраняю и проверяю подключение к NVR...";
    const res = await api("/api/nvrs", { method: "POST", body: JSON.stringify(payload) });
    if (!res.ok) {
      $("nvrFormMsg").textContent = res.error || "Ошибка сохранения NVR";
      return;
    }
    const t = res.test;
    $("nvrFormMsg").textContent = t?.ok
      ? `Подключено: ${t.device_name || t.model || "Hikvision NVR"} (каналов: ${t.channels_count ?? "?"})`
      : `Сохранено, но NVR не ответил: ${t?.error || "проверьте IP/порт/пароль"}`;
    state.activeNvr = res.nvr_id || "all";
    await loadState(false);
    renderSettingsNvrList(res.config?.nvrs || []);
  });

  $("btnSaveCamOverride").addEventListener("click", async () => {
    if (!state.activeCam) return;
    const res = await api("/api/channel-override", {
      method: "POST",
      body: JSON.stringify({
        nvr_id: state.activeCam.nvr_id || state.activeNvr,
        channel: state.activeCam.channel,
        snapshot_url: $("ovSnapUrl").value.trim(),
        rtsp_url: $("ovRtspUrl").value.trim(),
        username: $("ovUser").value.trim(),
        password: $("ovPass").value,
      }),
    });
    showToast(res.ok ? `Источник для CH ${state.activeCam.channel} сохранён` : res.error || "Ошибка сохранения");
  });

  $("btnRecaptureOne").addEventListener("click", async () => {
    if (!state.activeCam) return;
    const wasLive = state.modalSlot === "live";
    const res = await api("/api/capture", {
      method: "POST",
      body: JSON.stringify({
        nvr_id: state.activeCam.nvr_id || state.activeNvr,
        channel: state.activeCam.channel,
      }),
    });
    if (!res.ok) {
      showToast(res.error || "Ошибка сохранения фото");
      return;
    }
    showToast(`Фото CH ${state.activeCam.channel} сохранено в ${res.date}/${res.slot_folder || slotLabelRu(res.slot)}`);
    await loadState(true);
    if (!wasLive) {
      const updated = (state.run?.cameras || []).find(
        (c) => c.channel === state.activeCam.channel && c.nvr_id === state.activeCam.nvr_id
      );
      if (updated) openCamModal(updated, "current");
    }
  });

  $("btnDiagCam").addEventListener("click", async () => {
    if (!state.activeCam) return;
    const res = await api("/api/diagnose", {
      method: "POST",
      body: JSON.stringify({
        nvr_id: state.activeCam.nvr_id || state.activeNvr,
        host: state.activeCam.ip || "",
        channel: state.activeCam.channel,
      }),
    });
    if (!res.ok && res.error) {
      showToast(res.error);
      return;
    }
    const ports = Object.entries(res.ports || {}).map(([p, v]) => `${p}:${v.open ? "OPEN" : "CLOSED"}`).join(" ");
    showToast(`Ping: ${res.ping_ok ? "OK" : "FAIL"} | ${ports}`);
  });

  $("btnAskAboutCam").addEventListener("click", () => {
    if (!state.activeCam) return;
    const { channel, name, nvr_name } = state.activeCam;
    closeCamModal();
    sendChat(`Проверь камеру CH ${channel} (${name}, ${nvr_name || "NVR"}): что с ней сейчас и как устранить проблему?`);
  });

  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => sendChat(chip.dataset.prompt));
  });

  $("chatForm").addEventListener("submit", (e) => {
    e.preventDefault();
    sendChat($("chatInput").value);
  });
  $("chatInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendChat($("chatInput").value);
    }
  });

  $("cfgProvider").addEventListener("change", () => {
    $("openaiFields").classList.toggle("hidden", $("cfgProvider").value !== "openai");
  });

  $("settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const res = await api("/api/config", {
      method: "POST",
      body: JSON.stringify({
        schedule: { morning: $("cfgMorning").value || "08:30", evening: $("cfgEvening").value || "20:30" },
        llm: {
          provider: $("cfgProvider").value,
          model: $("cfgModel").value.trim() || "huihui_ai/qwen3-abliterated:8b",
          api_base: $("cfgApiBase").value.trim(),
          api_key: $("cfgApiKey").value,
        },
      }),
    });
    $("settingsMsg").textContent = res.ok ? "Общие настройки сохранены." : res.error || "Ошибка сохранения";
    await loadState(true);
  });

  $("btnInstallSched").addEventListener("click", async () => {
    const res = await api("/api/schedule", {
      method: "POST",
      body: JSON.stringify({
        action: "install",
        morning: $("cfgMorning").value || "08:30",
        evening: $("cfgEvening").value || "20:30",
      }),
    });
    showToast(res.ok ? "Задачи Планировщика Windows установлены" : res.error || "Ошибка планировщика");
    await loadState(true);
    openSettings(false);
  });

  $("btnRemoveSched").addEventListener("click", async () => {
    const res = await api("/api/schedule", { method: "POST", body: JSON.stringify({ action: "remove" }) });
    showToast(res.ok ? "Задачи Планировщика удалены" : "Ошибка удаления задач");
    await loadState(true);
    openSettings(false);
  });

  $("btnTestToast").addEventListener("click", async () => {
    const res = await api("/api/test-toast", { method: "POST", body: "{}" });
    showToast(res.ok ? "Уведомление Windows отправлено" : res.error || "Ошибка Toast");
  });

  if ($("btnCheckRec")) {
    $("btnCheckRec").addEventListener("click", () => {
      showToast("Проверяю запись в архив HDD по всем камерам...");
      loadRecordingStatus(true);
    });
  }
  if ($("recChip")) {
    $("recChip").addEventListener("click", () => {
      showToast("Обновляю статус записи в архив HDD...");
      loadRecordingStatus(true);
    });
  }

  // Video Archive controls (multi-camera grid + continuous 24h zoomable timeline)
  if ($("btnOpenCamArchive")) {
    $("btnOpenCamArchive").addEventListener("click", () => {
      if (!state.activeCam) return;
      const nid = state.activeCam.nvr_id || state.activeNvr || "nvr-1";
      state.archCamKey = `${nid}:${state.activeCam.channel}`;
      state.archGridCols = 1;
      document.querySelectorAll("[data-arch-grid]").forEach((b) => b.classList.toggle("active", Number(b.dataset.archGrid) === 1));
      closeCamModal();
      switchSection("archive");
    });
  }

  document.querySelectorAll("[data-arch-grid]").forEach((btn) => {
    btn.addEventListener("click", () => setArchGridCols(Number(btn.dataset.archGrid) || 2, true));
  });

  if ($("btnArchPrevPage")) {
    $("btnArchPrevPage").addEventListener("click", () => {
      const wasPlaying = state.archPlaying;
      const curSec = state.archCurrentSec;
      state.archPage = Math.max(0, state.archPage - 1);
      stopArchivePlayback(true);
      renderArchGridTiles();
      renderArchTimelineAndList();
      if (wasPlaying) playArchiveAt(curSec);
    });
  }
  if ($("btnArchNextPage")) {
    $("btnArchNextPage").addEventListener("click", () => {
      const cams = state.run?.cameras || [];
      const perPage = state.archGridCols === 3 ? 9 : 4;
      const maxPage = Math.max(0, Math.ceil(cams.length / perPage) - 1);
      const wasPlaying = state.archPlaying;
      const curSec = state.archCurrentSec;
      state.archPage = Math.min(maxPage, state.archPage + 1);
      stopArchivePlayback(true);
      renderArchGridTiles();
      renderArchTimelineAndList();
      if (wasPlaying) playArchiveAt(curSec);
    });
  }

  const toggleArchList = (open) => {
    state.archListOpen = open;
    if ($("archListCol")) $("archListCol").classList.toggle("hidden", !open);
    if ($("archLayout")) $("archLayout").classList.toggle("list-collapsed", !open);
    if ($("btnArchToggleList")) $("btnArchToggleList").classList.toggle("btn-primary", open);
    if ($("btnArchToggleList")) $("btnArchToggleList").classList.toggle("btn-ghost", !open);
  };
  if ($("btnArchToggleList")) $("btnArchToggleList").addEventListener("click", () => toggleArchList(!state.archListOpen));
  if ($("btnArchCloseList")) $("btnArchCloseList").addEventListener("click", () => toggleArchList(false));

  if ($("archCamSelect")) {
    $("archCamSelect").addEventListener("change", (e) => {
      state.archCamKey = e.target.value;
      const wasPlaying = state.archPlaying;
      const curSec = state.archCurrentSec;
      stopArchivePlayback(true);
      loadArchiveDates(false);
      renderArchGridTiles();
      renderArchTimelineAndList();
      if (wasPlaying && state.archMergedBars.length) playArchiveAt(curSec);
    });
  }
  if ($("archDateInput")) {
    $("archDateInput").addEventListener("change", (e) => selectArchDate(e.target.value));
  }
  if ($("btnArchPrevDay")) $("btnArchPrevDay").addEventListener("click", () => shiftArchDateByDays(-1));
  if ($("btnArchNextDay")) $("btnArchNextDay").addEventListener("click", () => shiftArchDateByDays(1));
  if ($("btnArchRefresh")) {
    $("btnArchRefresh").addEventListener("click", () => {
      state.archGridCache.clear();
      loadArchiveDates(true);
      loadArchiveGridData(true);
    });
  }
  if ($("btnArchPrevMonth")) {
    $("btnArchPrevMonth").addEventListener("click", () => {
      state.archMonth -= 1;
      if (state.archMonth < 1) { state.archMonth = 12; state.archYear -= 1; }
      loadArchiveDates(false);
    });
  }
  if ($("btnArchNextMonth")) {
    $("btnArchNextMonth").addEventListener("click", () => {
      state.archMonth += 1;
      if (state.archMonth > 12) { state.archMonth = 1; state.archYear += 1; }
      loadArchiveDates(false);
    });
  }

  document.querySelectorAll("[data-arch-zoom]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.archZoomHours = Number(btn.dataset.archZoom) || 24;
      document.querySelectorAll("[data-arch-zoom]").forEach((b) => b.classList.toggle("active", Number(b.dataset.archZoom) === state.archZoomHours));
      renderArchTimelineAndList();
    });
  });

  const tlBar = $("archTimelineBar");
  if (tlBar) {
    let dragging = false;
    const secFromClientX = (clientX) => {
      const r = tlBar.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width)));
      const win = getArchTimelineWindow();
      return Math.floor(win.start + ratio * win.span);
    };
    tlBar.addEventListener("mousemove", (e) => {
      const sec = secFromClientX(e.clientX);
      if ($("archHoverTime")) $("archHoverTime").textContent = fmtSecHms(sec);
      if (dragging) {
        state.archCurrentSec = sec;
        updateArchPlayheadUI();
      }
    });
    tlBar.addEventListener("mousedown", (e) => {
      dragging = true;
      state.archCurrentSec = secFromClientX(e.clientX);
      updateArchPlayheadUI();
    });
    window.addEventListener("mouseup", (e) => {
      if (!dragging) return;
      dragging = false;
      jumpArchiveToDaySecond(secFromClientX(e.clientX));
    });
    tlBar.addEventListener("mouseleave", () => {
      if ($("archHoverTime")) $("archHoverTime").textContent = "";
    });
    tlBar.addEventListener("click", (e) => {
      jumpArchiveToDaySecond(secFromClientX(e.clientX));
    });
  }

  if ($("btnArchPlayPause")) {
    $("btnArchPlayPause").addEventListener("click", () => {
      if (state.archPlaying) {
        stopArchivePlayback(true);
        setArchHud("⏸ ПАУЗА", "");
      } else {
        const bars = state.archMergedBars || [];
        if (!bars.length) {
          showToast("Нет записей для воспроизведения за выбранную дату");
          return;
        }
        const target = state.archCurrentSec > 0 ? state.archCurrentSec : bars[bars.length - 1].start_sec;
        jumpArchiveToDaySecond(target);
      }
    });
  }
  if ($("btnArchStop")) {
    $("btnArchStop").addEventListener("click", () => {
      stopArchivePlayback(true);
      setArchHud("Остановлено", "");
    });
  }
  if ($("btnArchBack30")) $("btnArchBack30").addEventListener("click", () => seekArchiveBySeconds(-30));
  if ($("btnArchFwd30")) $("btnArchFwd30").addEventListener("click", () => seekArchiveBySeconds(30));

  document.querySelectorAll("[data-arch-speed]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sp = Number(btn.dataset.archSpeed) || 1;
      state.archScale = sp;
      document.querySelectorAll("[data-arch-speed]").forEach((b) => b.classList.toggle("active", Number(b.dataset.archSpeed) === sp));
      if (state.archPlaying) playArchiveAt(state.archCurrentSec);
    });
  });

  if ($("btnArchSnap")) {
    $("btnArchSnap").addEventListener("click", () => {
      const cam = getSelectedArchCam() || getVisibleArchCams()[0];
      const key = cam ? `${cam.nvr_id || state.activeNvr || "nvr-1"}:${cam.channel}` : "";
      const cvs = (key && document.querySelector(`[data-arch-canvas-key="${key}"]`)) || document.querySelector("#archGrid canvas.arch-canvas:not(.hidden)");
      if (!cvs || cvs.classList.contains("hidden") || !cvs.width) {
        showToast("Сначала запустите воспроизведение видеозаписи");
        return;
      }
      const a = document.createElement("a");
      a.href = cvs.toDataURL("image/jpeg", 0.92);
      const tSafe = fmtSecHms(state.archCurrentSec).replace(/:/g, "-");
      a.download = `CH${String(cam?.channel || 1).padStart(2, "0")}_${state.archDate}_${tSafe}.jpg`;
      a.click();
      showToast("Кадр сохранён");
    });
  }

  if ($("btnArchDownload")) {
    $("btnArchDownload").addEventListener("click", () => {
      const cam = getSelectedArchCam() || getVisibleArchCams()[0];
      const cData = getArchCamData(cam);
      const segs = cData?.segments || state.archSegments || [];
      const seg = state.archActiveSeg || segs.find((s) => state.archCurrentSec >= s.start_sec && state.archCurrentSec <= s.end_sec) || segs[segs.length - 1];
      if (!seg || !cam) {
        showToast("Нет выбранного фрагмента для скачивания");
        return;
      }
      if (state.data?.demo_mode) {
        showToast("Скачивание доступно при подключении реального NVR");
        return;
      }
      const nid = cam.nvr_id || state.activeNvr || "nvr-1";
      const fname = `CH${String(cam.channel).padStart(2, "0")}_${state.archDate}_${seg.start_hms.replace(/:/g, "-")}.mp4`;
      const url = `/api/archive/download?nvr=${encodeURIComponent(nid)}&path=${encodeURIComponent(seg.playback_path)}&name=${encodeURIComponent(fname)}`;
      window.open(url, "_blank");
    });
  }

  window.addEventListener("beforeunload", () => {
    if (state.archPlaying && navigator.sendBeacon) {
      navigator.sendBeacon("/api/archive/stop", "{}");
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  applyAiDrawerState();
  wireEvents();
  loadState(false);
  let lastWide = window.innerWidth >= 900;
  window.addEventListener("resize", () => {
    const isWide = window.innerWidth >= 900;
    if (lastWide && !isWide && state.aiOpen) {
      state.aiOpen = false;
      applyAiDrawerState();
    }
    lastWide = isWide;
  });

  setInterval(() => {
    if (!document.hidden) loadRecordingStatus(false);
  }, 120000);
});
