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
  // Video Archive Playback (zero-freeze clip & date switching)
  archCamKey: "",
  archDate: "",
  archYear: new Date().getFullYear(),
  archMonth: new Date().getMonth() + 1,
  archDates: [],
  archSegments: [],
  archActiveSeg: null,
  archOffsetSec: 0,
  archCurrentSec: 0,
  archScale: 1,
  archPlaying: false,
  archPlayGen: 0,
  archAbortCtrl: null,
  archDecoder: null,
  archSwitchTimer: null,
  archDemoTimer: null,
  archListAbort: null,
  archDatesAbort: null,
  archSegmentsCache: new Map(),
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
      slot.decoder.decode(
        new EncodedVideoChunk({
          type: isKey ? "key" : "delta",
          timestamp: tsMs * 1000,
          data: bytes,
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
      const h264Codecs = [cfgObj.codec || "avc1.42e01e", "avc1.4d001f", "avc1.640028"];
      const h265Codecs = [cfgObj.codec || "hev1.1.6.L93.B0", "hvc1.1.6.L93.B0"];
      const candidates = [];
      if (rawCodec === "h265") {
        const accelOrder = forceSoftware ? ["prefer-software", "no-preference"] : ["no-preference", "prefer-software"];
        for (const hw of accelOrder) {
          for (const c of h265Codecs) {
            candidates.push({ codec: c, hardwareAcceleration: hw, optimizeForLatency: true, hevc: { format: "annexb" } });
          }
        }
      } else {
        const accelOrder = preferSwH264 ? ["prefer-software", "no-preference"] : ["no-preference", "prefer-software"];
        for (const hw of accelOrder) {
          for (const c of h264Codecs) {
            candidates.push({ codec: c, hardwareAcceleration: hw, optimizeForLatency: true, avc: { format: "annexb" } });
          }
        }
      }
      let chosenCfg = null;
      for (const cand of candidates) {
        try {
          const sup = await VideoDecoder.isConfigSupported(cand);
          if (sup && sup.supported) {
            chosenCfg = cand;
            break;
          }
        } catch {}
      }
      if (!chosenCfg || abortCtrl.signal.aborted) {
        failSlot(slot);
        return;
      }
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
              slot.lastCfgObj.raw_codec === cfgObj.raw_codec;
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

function setArchHud(badgeText, stateClass = "", overlayText = "") {
  const b = $("archPlayBadge");
  if (b) {
    b.textContent = badgeText;
    b.className = `arch-hud-badge arch-hud-left mono ${stateClass}`.trim();
  }
  const ov = $("archEmptyOverlay");
  const ovTxt = $("archOverlayText");
  if (ov && ovTxt) {
    if (overlayText) {
      ovTxt.textContent = overlayText;
      ov.classList.remove("hidden");
    } else {
      ov.classList.add("hidden");
    }
  }
}

function updateArchPlayheadUI() {
  const ph = $("archPlayhead");
  const tb = $("archTimeBadge");
  if (tb) {
    tb.textContent = state.archDate ? `${state.archDate} ${fmtSecHms(state.archCurrentSec)}` : "--:--:--";
  }
  if (ph) {
    if (state.archActiveSeg) {
      const pct = Math.max(0, Math.min(100, (state.archCurrentSec / 86400) * 100));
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
  if (state.archDecoder) {
    try { if (state.archDecoder.state !== "closed") state.archDecoder.close(); } catch {}
    state.archDecoder = null;
  }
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

function renderArchTimelineAndList() {
  const segs = state.archSegments || [];
  const tlBox = $("archTimelineSegs");
  const listBox = $("archSegList");
  const cntEl = $("archSegCount");
  if (cntEl) cntEl.textContent = String(segs.length);

  if (tlBox) {
    tlBox.innerHTML = "";
    for (const s of segs) {
      const div = document.createElement("div");
      const active = state.archActiveSeg && state.archActiveSeg.id === s.id;
      div.className = `arch-tl-seg type-${s.record_type || "timing"} ${active ? "is-active" : ""}`.trim();
      div.style.left = `${s.timeline_left_pct}%`;
      div.style.width = `${s.timeline_width_pct}%`;
      tlBox.appendChild(div);
    }
  }

  if (listBox) {
    listBox.innerHTML = "";
    if (!segs.length) {
      listBox.innerHTML = `<div class="muted mono small-note" style="padding:16px 8px;">Записей за ${state.archDate || "выбранную дату"} не найдено. Выберите другую дату на панели выше.</div>`;
      return;
    }
    // Show newest clips at top for fast incident lookup
    const ordered = [...segs].reverse();
    for (const seg of ordered) {
      const btn = document.createElement("button");
      btn.type = "button";
      const active = state.archActiveSeg && state.archActiveSeg.id === seg.id;
      btn.className = `arch-seg-item ${active ? "active" : ""}`;
      btn.dataset.segId = seg.id;
      const szTxt = seg.size_mb ? `${seg.size_mb} МБ` : "";
      btn.innerHTML = `
        <div class="arch-seg-top">
          <span class="mono">${seg.start_hms} — ${seg.end_hms}</span>
          <span class="arch-type-pill type-${seg.record_type || "timing"}">${seg.record_label || "Запись"}</span>
        </div>
        <div class="arch-seg-meta mono">
          <span>Длительность: ${fmtDurationRu(seg.duration_sec)}</span>
          <span>${szTxt}</span>
        </div>
      `;
      btn.addEventListener("click", () => playArchiveSegment(seg, 0));
      listBox.appendChild(btn);
    }
  }
}

function highlightActiveArchSegment() {
  const activeId = state.archActiveSeg?.id || "";
  document.querySelectorAll("#archSegList .arch-seg-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.segId === activeId);
  });
  const segs = state.archSegments || [];
  const tlNodes = document.querySelectorAll("#archTimelineSegs .arch-tl-seg");
  tlNodes.forEach((node, idx) => {
    node.classList.toggle("is-active", Boolean(segs[idx] && segs[idx].id === activeId));
  });
}

async function loadArchiveSegments(forceRefresh = false) {
  const cam = getSelectedArchCam();
  if (!cam || !state.archDate) return;
  stopArchivePlayback(true);
  state.archActiveSeg = null;
  state.archOffsetSec = 0;
  state.archCurrentSec = 0;
  updateArchPlayheadUI();

  const img = $("archPreviewImg");
  const cvs = $("archCanvas");
  if (cvs) cvs.classList.add("hidden");
  if (img) {
    if (cam.image_url) {
      img.src = `${cam.image_url}?t=${Date.now()}`;
      img.classList.remove("hidden");
    } else {
      img.classList.add("hidden");
    }
  }

  const nid = cam.nvr_id || state.activeNvr || "nvr-1";
  const cacheKey = `${nid}:${cam.channel}:${state.archDate}`;
  if (!forceRefresh && state.archSegmentsCache.has(cacheKey)) {
    const cached = state.archSegmentsCache.get(cacheKey);
    state.archSegments = cached.segments || [];
    $("archSummaryText").textContent = cached.count
      ? `${cached.count} фрагм. · всего ${fmtDurationRu(cached.total_duration_sec)}`
      : `За ${state.archDate} записей в архиве нет`;
    renderArchTimelineAndList();
    setArchHud("Готов", "", state.archSegments.length ? "Нажмите на любую запись справа или кликните по шкале" : `За ${state.archDate} записей в архиве нет`);
    return;
  }

  if (state.archListAbort) {
    try { state.archListAbort.abort(); } catch {}
  }
  const ctrl = new AbortController();
  state.archListAbort = ctrl;
  $("archSummaryText").textContent = `Загружаю архив CH ${String(cam.channel).padStart(2, "0")} за ${state.archDate}...`;
  setArchHud("Поиск...", "", "Загружаю список записей с NVR...");
  $("archSegList").innerHTML = `<div class="muted mono small-note" style="padding:14px 8px;">Запрос архива с NVR...</div>`;

  try {
    const url = `/api/archive/segments?nvr=${encodeURIComponent(nid)}&channel=${cam.channel}&date=${encodeURIComponent(state.archDate)}`;
    const res = await fetch(url, { signal: ctrl.signal, cache: "no-store" });
    const data = await res.json();
    if (ctrl.signal.aborted) return;
    if (!data.ok) {
      state.archSegments = [];
      $("archSummaryText").textContent = data.error || "Ошибка чтения архива";
      renderArchTimelineAndList();
      setArchHud("Ошибка", "is-err", data.error || "Не удалось получить список записей архива");
      return;
    }
    state.archSegmentsCache.set(cacheKey, data);
    state.archSegments = data.segments || [];
    $("archSummaryText").textContent = data.count
      ? `${data.count} фрагм. · всего ${fmtDurationRu(data.total_duration_sec)}`
      : `За ${state.archDate} записей в архиве нет`;
    renderArchTimelineAndList();
    setArchHud(
      state.archSegments.length ? "Готов" : "Нет записей",
      state.archSegments.length ? "" : "is-err",
      state.archSegments.length ? "Выберите запись справа или кликните по шкале времени" : `За ${state.archDate} записей на HDD не найдено`
    );
  } catch (err) {
    if (err?.name !== "AbortError") {
      state.archSegments = [];
      renderArchTimelineAndList();
      setArchHud("Ошибка", "is-err", "Сетевая ошибка при чтении архива");
    }
  }
}

function playArchiveSegment(seg, offsetSec = 0) {
  if (!seg) return;
  const clampedOffset = Math.max(0, Math.min(Math.max(0, (seg.duration_sec || 1) - 2), Math.floor(offsetSec || 0)));
  // Synchronous instant cancel of previous stream/decoder so switching clips NEVER hangs
  stopArchivePlayback(false);
  const gen = state.archPlayGen;
  state.archActiveSeg = seg;
  state.archOffsetSec = clampedOffset;
  state.archCurrentSec = seg.start_sec + clampedOffset;
  state.archPlaying = true;
  highlightActiveArchSegment();
  updateArchPlayheadUI();
  setArchHud(`Буферизация ${state.archScale}×...`, "", "");

  // Light 90ms debounce protects NVR when user clicks rapidly through clips or timeline
  state.archSwitchTimer = setTimeout(() => {
    if (gen !== state.archPlayGen) return;
    _startArchiveStream(gen, seg, clampedOffset);
  }, 90);
}

async function _startArchiveStream(gen, seg, offsetSec) {
  const cam = getSelectedArchCam();
  if (!cam || gen !== state.archPlayGen) return;
  const cvs = $("archCanvas");
  const img = $("archPreviewImg");

  // Demo mode preview playback (advances timeline cleanly without real NVR)
  if (state.data?.demo_mode) {
    if (cvs) cvs.classList.add("hidden");
    if (img && cam.image_url) {
      img.src = `${cam.image_url}?t=${Date.now()}`;
      img.classList.remove("hidden");
    }
    setArchHud(`● DEMO ${state.archScale}×`, "is-playing", "");
    state.archDemoTimer = setInterval(() => {
      if (gen !== state.archPlayGen || !state.archPlaying) {
        clearInterval(state.archDemoTimer);
        state.archDemoTimer = null;
        return;
      }
      state.archCurrentSec += state.archScale;
      if (state.archCurrentSec >= seg.end_sec) {
        state.archCurrentSec = seg.end_sec;
        state.archPlaying = false;
        clearInterval(state.archDemoTimer);
        state.archDemoTimer = null;
        setArchHud("Завершено", "", "Фрагмент завершён — выберите следующую запись");
      }
      updateArchPlayheadUI();
    }, 1000);
    return;
  }

  if (!HAS_WEBCODECS) {
    state.archPlaying = false;
    updateArchPlayheadUI();
    setArchHud("Нет WebCodecs", "is-err", "Браузер не поддерживает WebCodecs — используйте «Скачать клип» или откройте в Chrome.");
    return;
  }

  const nid = cam.nvr_id || state.activeNvr || "nvr-1";
  const abortCtrl = new AbortController();
  state.archAbortCtrl = abortCtrl;
  const playUrl =
    `/api/archive/play?nvr=${encodeURIComponent(nid)}&path=${encodeURIComponent(seg.playback_path)}` +
    `&scale=${encodeURIComponent(state.archScale)}&offset_sec=${encodeURIComponent(offsetSec)}&t=${Date.now()}`;

  let decoder = null;
  let configured = false;
  let configuring = false;
  let gotKey = false;
  let pendingChunks = [];
  let lastCfgObj = null;
  let totalDecoded = 0;
  let greenCount = 0;
  let retriedSw = false;
  let errCount = 0;
  let failed = false;

  const failArchive = (msg) => {
    if (failed || gen !== state.archPlayGen) return;
    failed = true;
    try { abortCtrl.abort(); } catch {}
    try { if (decoder && decoder.state !== "closed") decoder.close(); } catch {}
    decoder = null;
    if (state.archDecoder) state.archDecoder = null;
    if (cvs) cvs.classList.add("hidden");
    state.archPlaying = false;
    updateArchPlayheadUI();
    setArchHud("Ошибка", "is-err", msg);
  };

  const decodeChunk = (isKey, tsMs, bytes) => {
    if (failed || gen !== state.archPlayGen || !configured || !decoder || decoder.state !== "configured") return;
    if (!gotKey) {
      if (!isKey) return;
      gotKey = true;
    }
    if (!isKey && decoder.decodeQueueSize > 12) {
      gotKey = false;
      return;
    }
    try {
      decoder.decode(new EncodedVideoChunk({ type: isKey ? "key" : "delta", timestamp: tsMs * 1000, data: bytes }));
      const playedSec = Math.floor((tsMs / 1000) * state.archScale);
      const nextSec = Math.min(seg.end_sec, seg.start_sec + offsetSec + playedSec);
      if (nextSec !== state.archCurrentSec) {
        state.archCurrentSec = nextSec;
        updateArchPlayheadUI();
      }
    } catch {
      gotKey = false;
    }
  };

  const configureArchDecoder = async (cfgObj, forceSw = false) => {
    if (failed || configuring || gen !== state.archPlayGen || abortCtrl.signal.aborted) return;
    configuring = true;
    lastCfgObj = cfgObj;
    try {
      const rawCodec = (cfgObj.raw_codec || "h264").toLowerCase();
      const h264List = [cfgObj.codec || "avc1.42e01e", "avc1.4d001f", "avc1.640028"];
      const h265List = [cfgObj.codec || "hev1.1.6.L93.B0", "hvc1.1.6.L93.B0"];
      const candidates = [];
      if (rawCodec === "h265") {
        const order = forceSw ? ["prefer-software", "no-preference"] : ["no-preference", "prefer-software"];
        for (const hw of order) for (const c of h265List) candidates.push({ codec: c, hardwareAcceleration: hw, optimizeForLatency: true, hevc: { format: "annexb" } });
      } else {
        const order = ["prefer-software", "no-preference"];
        for (const hw of order) for (const c of h264List) candidates.push({ codec: c, hardwareAcceleration: hw, optimizeForLatency: true, avc: { format: "annexb" } });
      }
      let chosen = null;
      for (const cand of candidates) {
        try {
          const sup = await VideoDecoder.isConfigSupported(cand);
          if (sup && sup.supported) { chosen = cand; break; }
        } catch {}
      }
      if (!chosen || gen !== state.archPlayGen || abortCtrl.signal.aborted) {
        failArchive(`Кодек ${rawCodec.toUpperCase()} не поддерживается браузером — нажмите «Скачать клип».`);
        return;
      }
      if (decoder && decoder.state !== "closed") {
        try { decoder.close(); } catch {}
      }
      const dec = new VideoDecoder({
        output: (vframe) => {
          try {
            if (gen !== state.archPlayGen || abortCtrl.signal.aborted || !cvs || !cvs.isConnected) return;
            totalDecoded += 1;
            const shouldProbe = totalDecoded <= 12 || greenCount > 0 || (totalDecoded % 10 === 0);
            if (shouldProbe && isGreenCorruptFrame(vframe)) {
              greenCount += 1;
              if (greenCount === 3 && !retriedSw && lastCfgObj) {
                retriedSw = true;
                configured = false;
                gotKey = false;
                const oldDec = decoder;
                decoder = null;
                setTimeout(() => {
                  try { if (oldDec && oldDec.state !== "closed") oldDec.close(); } catch {}
                  configureArchDecoder(lastCfgObj, true);
                }, 0);
              } else if (greenCount >= 6) {
                setTimeout(() => failArchive("Кодек камеры (H.265+ Smart) не декодируется в Chrome — нажмите «Скачать клип» для просмотра."), 0);
              }
              return;
            }
            greenCount = 0;
            drawVideoFrameToCanvas(cvs, vframe);
            if (img) img.classList.add("hidden");
            errCount = 0;
            setArchHud(`● PLAY ${state.archScale}×`, "is-playing", "");
          } finally {
            vframe.close();
          }
        },
        error: () => {
          if (gen !== state.archPlayGen) return;
          errCount += 1;
          gotKey = false;
          if (errCount >= 3) {
            failArchive("Ошибка декодирования архивного потока — нажмите «Скачать клип» или выберите другую запись.");
          } else {
            configured = false;
            try { if (decoder && decoder.state !== "closed") decoder.close(); } catch {}
            decoder = null;
            configureArchDecoder(cfgObj, true);
          }
        },
      });
      dec.configure(chosen);
      decoder = dec;
      state.archDecoder = dec;
      configured = true;
      gotKey = false;
      if (pendingChunks.length) {
        const queued = pendingChunks.splice(0);
        for (const q of queued) decodeChunk(q.isKey, q.tsMs, q.bytes);
      }
    } catch {
      failArchive("Не удалось инициализировать видеодекодер архива.");
    } finally {
      configuring = false;
    }
  };

  try {
    const resp = await fetch(playUrl, { signal: abortCtrl.signal, cache: "no-store" });
    if (gen !== state.archPlayGen) return;
    if (!resp.ok || !resp.body) {
      failArchive(`NVR вернул HTTP ${resp.status} при запуске архива.`);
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
        const flags = dv.getUint16(off + 2, false);
        const tsMs = dv.getUint32(off + 4, false);
        const plen = dv.getUint32(off + 8, false);
        if (buf.length - off < 12 + plen) break;
        const payload = buf.subarray(off + 12, off + 12 + plen);
        off += 12 + plen;

        if (msgType === 1) {
          try {
            const cfgObj = JSON.parse(new TextDecoder().decode(payload));
            const same = configured && !configuring && lastCfgObj && lastCfgObj.codec === cfgObj.codec && lastCfgObj.raw_codec === cfgObj.raw_codec;
            if (!same) configureArchDecoder(cfgObj);
          } catch {}
        } else if (msgType === 2) {
          const isKey = (flags & 1) !== 0;
          const copyBytes = payload.slice();
          if (configuring || !configured) {
            if (isKey) pendingChunks = [{ isKey: true, tsMs, bytes: copyBytes }];
            else if (pendingChunks.length > 0 && pendingChunks.length < 24) pendingChunks.push({ isKey: false, tsMs, bytes: copyBytes });
            else pendingChunks = [];
            continue;
          }
          decodeChunk(isKey, tsMs, copyBytes);
        } else if (msgType === 3) {
          const txt = new TextDecoder().decode(payload);
          failArchive(`Ошибка воспроизведения: ${txt}`);
          return;
        } else if (msgType === 4) {
          state.archPlaying = false;
          updateArchPlayheadUI();
          setArchHud("Завершено", "", "Фрагмент завершён — выберите следующую запись");
          return;
        }
      }
      if (off > 0) buf = buf.slice(off);
    }

    if (gen === state.archPlayGen && !failed && !abortCtrl.signal.aborted) {
      state.archPlaying = false;
      updateArchPlayheadUI();
      if (totalDecoded > 0) setArchHud("Завершено", "", "");
      else setArchHud("Остановлено", "", "Поток архива завершён — выберите запись");
    }
  } catch (err) {
    if (err?.name !== "AbortError" && gen === state.archPlayGen && !failed) {
      failArchive("Соединение с потоком архива прервано.");
    }
  }
}

function selectArchDate(dateStr) {
  if (!dateStr) return;
  state.archDate = dateStr;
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
  loadArchiveSegments(false);
}

function shiftArchDateByDays(deltaDays) {
  const base = state.archDate ? new Date(`${state.archDate}T12:00:00`) : new Date();
  base.setDate(base.getDate() + deltaDays);
  const iso = `${base.getFullYear()}-${String(base.getMonth() + 1).padStart(2, "0")}-${String(base.getDate()).padStart(2, "0")}`;
  selectArchDate(iso);
}

function seekArchiveBySeconds(deltaSec) {
  const segs = state.archSegments || [];
  if (!segs.length) return;
  const seg = state.archActiveSeg || segs[segs.length - 1];
  const targetDaySec = Math.max(0, Math.min(86399, (state.archActiveSeg ? state.archCurrentSec : seg.start_sec) + deltaSec));
  jumpArchiveToDaySecond(targetDaySec);
}

function jumpArchiveToDaySecond(targetSec) {
  const segs = state.archSegments || [];
  if (!segs.length) {
    showToast("За эту дату записей нет");
    return;
  }
  let chosen = segs.find((s) => targetSec >= s.start_sec && targetSec <= s.end_sec);
  let offset = 0;
  if (chosen) {
    offset = Math.max(0, targetSec - chosen.start_sec);
  } else {
    // Pick nearest following segment, or last segment before targetSec
    chosen = segs.find((s) => s.start_sec >= targetSec) || segs[segs.length - 1];
    offset = 0;
  }
  playArchiveSegment(chosen, offset);
}

function openArchiveSection() {
  if (!state.archDate) {
    state.archDate = localIsoToday();
    state.archYear = Number(state.archDate.slice(0, 4));
    state.archMonth = Number(state.archDate.slice(5, 7));
  }
  if ($("archDateInput")) $("archDateInput").value = state.archDate;
  renderArchCamSelect();
  loadArchiveDates(false);
  loadArchiveSegments(false);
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

  // Video Archive controls
  if ($("btnOpenCamArchive")) {
    $("btnOpenCamArchive").addEventListener("click", () => {
      if (!state.activeCam) return;
      const nid = state.activeCam.nvr_id || state.activeNvr || "nvr-1";
      state.archCamKey = `${nid}:${state.activeCam.channel}`;
      closeCamModal();
      switchSection("archive");
    });
  }

  if ($("archCamSelect")) {
    $("archCamSelect").addEventListener("change", (e) => {
      state.archCamKey = e.target.value;
      loadArchiveDates(false);
      loadArchiveSegments(false);
    });
  }
  if ($("archDateInput")) {
    $("archDateInput").addEventListener("change", (e) => selectArchDate(e.target.value));
  }
  if ($("btnArchPrevDay")) $("btnArchPrevDay").addEventListener("click", () => shiftArchDateByDays(-1));
  if ($("btnArchNextDay")) $("btnArchNextDay").addEventListener("click", () => shiftArchDateByDays(1));
  if ($("btnArchRefresh")) {
    $("btnArchRefresh").addEventListener("click", () => {
      state.archSegmentsCache.clear();
      loadArchiveDates(true);
      loadArchiveSegments(true);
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

  const tlBar = $("archTimelineBar");
  if (tlBar) {
    tlBar.addEventListener("mousemove", (e) => {
      const r = tlBar.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (e.clientX - r.left) / Math.max(1, r.width)));
      if ($("archHoverTime")) $("archHoverTime").textContent = fmtSecHms(ratio * 86400);
    });
    tlBar.addEventListener("mouseleave", () => {
      if ($("archHoverTime")) $("archHoverTime").textContent = "";
    });
    tlBar.addEventListener("click", (e) => {
      const r = tlBar.getBoundingClientRect();
      const ratio = Math.max(0, Math.min(1, (e.clientX - r.left) / Math.max(1, r.width)));
      jumpArchiveToDaySecond(Math.floor(ratio * 86400));
    });
  }

  if ($("btnArchPlayPause")) {
    $("btnArchPlayPause").addEventListener("click", () => {
      if (state.archPlaying) {
        stopArchivePlayback(true);
        setArchHud("⏸ ПАУЗА", "", "");
      } else {
        const seg = state.archActiveSeg || state.archSegments[state.archSegments.length - 1];
        if (!seg) {
          showToast("Нет записей для воспроизведения за выбранную дату");
          return;
        }
        const off = state.archActiveSeg ? Math.max(0, state.archCurrentSec - seg.start_sec) : 0;
        playArchiveSegment(seg, off);
      }
    });
  }
  if ($("btnArchStop")) {
    $("btnArchStop").addEventListener("click", () => {
      stopArchivePlayback(true);
      setArchHud("Остановлено", "", "Выберите запись справа или кликните по шкале времени");
    });
  }
  if ($("btnArchBack30")) $("btnArchBack30").addEventListener("click", () => seekArchiveBySeconds(-30));
  if ($("btnArchFwd30")) $("btnArchFwd30").addEventListener("click", () => seekArchiveBySeconds(30));

  document.querySelectorAll("[data-arch-speed]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sp = Number(btn.dataset.archSpeed) || 1;
      state.archScale = sp;
      document.querySelectorAll("[data-arch-speed]").forEach((b) => b.classList.toggle("active", Number(b.dataset.archSpeed) === sp));
      if (state.archPlaying && state.archActiveSeg) {
        const off = Math.max(0, state.archCurrentSec - state.archActiveSeg.start_sec);
        playArchiveSegment(state.archActiveSeg, off);
      }
    });
  });

  if ($("btnArchSnap")) {
    $("btnArchSnap").addEventListener("click", () => {
      const cvs = $("archCanvas");
      if (!cvs || cvs.classList.contains("hidden") || !cvs.width) {
        showToast("Сначала запустите воспроизведение видеозаписи");
        return;
      }
      const cam = getSelectedArchCam();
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
      const seg = state.archActiveSeg || state.archSegments[state.archSegments.length - 1];
      const cam = getSelectedArchCam();
      if (!seg || !cam) {
        showToast("Сначала выберите запись в списке");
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
