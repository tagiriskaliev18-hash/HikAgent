const state = {
  data: null,
  run: null,
  filter: "all",
  cols: 3,
  selectedDate: "",
  selectedSlot: "morning",
  activeCam: null,
  chatHistory: [],
  liveWall: false,
  liveWallTimer: null,
  liveWallSavedChannels: new Set(),
  liveQuality: "sub",
  modalSlot: "current",
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const bar = $("toastBar");
  bar.textContent = msg;
  bar.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => bar.classList.add("hidden"), 4000);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok && !data.error) {
    data.error = `HTTP ${res.status}`;
  }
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

function renderTopbar() {
  const d = state.data;
  const run = state.run || {};
  const summ = run.summary || { total: 0, ok: 0, warning: 0, offline: 0 };

  $("cntOk").textContent = summ.ok ?? 0;
  $("cntWarn").textContent = summ.warning ?? 0;
  $("cntOff").textContent = summ.offline ?? 0;
  $("fltAllCnt").textContent = summ.total ?? 0;
  $("fltProbCnt").textContent = (summ.warning ?? 0) + (summ.offline ?? 0);

  const pill = $("modePill");
  if (d?.demo_mode) {
    pill.textContent = "DEMO";
    pill.className = "pill pill-demo";
    $("demoBanner").classList.remove("hidden");
  } else if (run.ok) {
    pill.textContent = "NVR ONLINE";
    pill.className = "pill pill-ok";
    $("demoBanner").classList.add("hidden");
  } else {
    pill.textContent = "NVR OFFLINE";
    pill.className = "pill pill-off";
    $("demoBanner").classList.add("hidden");
  }

  $("hostLabel").textContent = run.host || "—";

  const disks = run.hdd || [];
  const hddChip = $("hddChip");
  if (!disks.length) {
    hddChip.innerHTML = `<span class="dot dot-warn"></span><span class="mono">HDD: —</span>`;
  } else {
    const allOk = disks.every((x) => x.healthy);
    hddChip.innerHTML = `<span class="dot ${allOk ? "dot-ok" : "dot-off"}"></span><span class="mono">HDD: ${allOk ? "OK" : "ERR"}</span>`;
  }

  const llm = d?.llm || {};
  $("llmModelLabel").textContent = (llm.model || "Ollama").split("/").pop();
  $("chatSub").textContent = `${llm.model || "Ollama"} · ${llm.online ? "ONLINE" : "OFFLINE"}`;

  const sched = d?.schedule?.config || {};
  const tasks = d?.schedule?.tasks || {};
  const installed = Object.values(tasks).some((t) => t.installed);
  $("schedPill").textContent = `${sched.morning || "08:30"} / ${sched.evening || "20:30"}${installed ? " · ON" : ""}`;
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

function renderCameraGrid() {
  const grid = $("cameraGrid");
  grid.className = `camera-grid cols-${state.cols}`;
  const cams = (state.run?.cameras || []).filter((c) =>
    state.filter === "problems" ? c.status !== "ok" : true
  );

  if (!cams.length) {
    grid.innerHTML = `<div class="muted mono" style="padding:24px 8px;">${
      state.filter === "problems" ? "Проблемных камер в этом срезе нет." : "Камеры не найдены — нажмите «Снять все» или настройте NVR."
    }</div>`;
    return;
  }

  grid.innerHTML = "";
  for (const cam of cams) {
    const card = document.createElement("article");
    const cls = cam.status === "warning" ? "is-warn" : cam.status !== "ok" ? "is-off" : "";
    card.className = `cam-card ${cls}`.trim();
    card.tabIndex = 0;

    const frame = document.createElement("div");
    frame.className = "cam-frame";
    if (cam.image_url || state.liveWall) {
      const img = document.createElement("img");
      img.dataset.camCh = String(cam.channel);
      if (state.liveWall && cam.online !== false) {
        const shouldSave = !state.liveWallSavedChannels.has(cam.channel);
        if (shouldSave) state.liveWallSavedChannels.add(cam.channel);
        img.src = `/api/live-frame/${cam.channel}?stream=sub&save=${shouldSave ? 1 : 0}&t=${Date.now()}`;
      } else if (cam.image_url) {
        img.src = `${cam.image_url}?t=${encodeURIComponent(state.run?.timestamp || Date.now())}`;
      }
      img.alt = cam.name;
      img.loading = "lazy";
      frame.appendChild(img);
    } else {
      const ph = document.createElement("div");
      ph.className = "cam-placeholder";
      ph.textContent = cam.status === "offline" ? "NO SIGNAL" : "НЕТ СНИМКА";
      frame.appendChild(ph);
    }

    const scrim = document.createElement("div");
    scrim.className = "cam-scrim";
    const issueTxt = (cam.issues && cam.issues[0]) || cam.ip || "—";
    scrim.innerHTML = `
      <div class="cam-row">
        <div class="cam-id-name">
          <span class="cam-ch">CH ${String(cam.channel).padStart(2, "0")}</span>
          <span class="cam-name"></span>
        </div>
        <span class="cam-status"><span class="dot ${statusDotClass(cam.status)}"></span>${state.liveWall && cam.online !== false ? "LIVE" : statusLabel(cam.status)}</span>
      </div>
      <div class="cam-sub">
        <span class="${cam.issues?.length ? "cam-issue" : "mono"}"></span>
        <span class="mono" data-cam-time="${cam.channel}">${state.liveWall ? "LIVE" : (cam.captured_at || "--:--")}</span>
      </div>
    `;
    scrim.querySelector(".cam-name").textContent = cam.name;
    scrim.querySelector(".cam-sub > span").textContent = issueTxt;

    frame.appendChild(scrim);
    card.appendChild(frame);
    card.addEventListener("click", () => openCamModal(cam));
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openCamModal(cam);
      }
    });
    grid.appendChild(card);
  }
}

function updateModalContent(cam, slotLabel) {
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
  $("modalMeta").textContent =
    `Срез: ${slotLabel} | Статус: ${statusLabel(cam.status)} | IP: ${cam.ip || "—"} | Метод: ${cam.method || "—"} | ` +
    `Разрешение: ${m.width || 0}×${m.height || 0} | Luma: ${m.mean_luma ?? "—"} | Std: ${m.std_luma ?? "—"} | Frozen Δ: ${m.frozen_diff ?? "—"}`;
  $("modalIssues").textContent = cam.issues?.length ? `Проблемы: ${cam.issues.join(" · ")}` : "Проблем не обнаружено.";
}

function stopLiveWall() {
  state.liveWall = false;
  if (state.liveWallTimer) {
    clearTimeout(state.liveWallTimer);
    state.liveWallTimer = null;
  }
  const btn = $("btnLiveWall");
  if (btn) btn.classList.remove("is-active");
}

async function tickLiveWall() {
  if (!state.liveWall) return;
  const modalOpen = !$("camModal").classList.contains("hidden");
  if (!modalOpen && !document.hidden) {
    const imgs = Array.from(document.querySelectorAll("#cameraGrid img[data-cam-ch]"));
    const batchSize = 3;
    for (let i = 0; i < imgs.length && state.liveWall; i += batchSize) {
      const batch = imgs.slice(i, i + batchSize);
      await Promise.all(
        batch.map(
          (img) =>
            new Promise((resolve) => {
              const ch = Number(img.dataset.camCh);
              const save = !state.liveWallSavedChannels.has(ch);
              if (save) state.liveWallSavedChannels.add(ch);
              const loader = new Image();
              loader.onload = () => {
                if (state.liveWall) {
                  img.src = loader.src;
                  const tEl = document.querySelector(`[data-cam-time="${ch}"]`);
                  if (tEl) tEl.textContent = new Date().toTimeString().slice(0, 8);
                }
                resolve();
              };
              loader.onerror = () => resolve();
              loader.src = `/api/live-frame/${ch}?stream=sub&save=${save ? 1 : 0}&t=${Date.now()}`;
            })
        )
      );
    }
  }
  if (state.liveWall) {
    state.liveWallTimer = setTimeout(tickLiveWall, 900);
  }
}

function toggleLiveWall() {
  if (state.liveWall) {
    stopLiveWall();
    renderCameraGrid();
    showToast("LIVE-режим остановлен — показаны сохранённые фото");
    return;
  }
  state.liveWall = true;
  state.liveWallSavedChannels.clear();
  $("btnLiveWall").classList.add("is-active");
  renderCameraGrid();
  showToast("LIVE-режим включён — кадры обновляются, фото сохраняются в папку с сегодняшней датой");
  state.liveWallTimer = setTimeout(tickLiveWall, 1000);
}

function stopModalStream() {
  const img = $("modalImg");
  if (state.modalSlot === "live" && img) {
    img.src = "";
  }
  state.modalSlot = "current";
  $("btnLiveQuality").classList.add("hidden");
}

function closeCamModal() {
  stopModalStream();
  $("camModal").classList.add("hidden");
}

function openCamModal(cam) {
  stopModalStream();
  state.activeCam = cam;
  const startInLive = state.liveWall && cam.online !== false;
  $("camModal").classList.remove("hidden");
  if (startInLive) {
    switchModalSlot("live");
  } else {
    document.querySelectorAll("#modalCompareGroup .seg-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.mslot === "current");
    });
    updateModalContent(cam, `${state.run?.date || "—"} / ${state.run?.slot || "—"}`);
  }
}

async function switchModalSlot(mslot) {
  if (!state.activeCam) return;
  if (state.modalSlot === "live" && mslot !== "live") {
    $("modalImg").src = "";
  }
  state.modalSlot = mslot;
  document.querySelectorAll("#modalCompareGroup .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mslot === mslot);
  });
  $("btnLiveQuality").classList.toggle("hidden", mslot !== "live");

  if (mslot === "live") {
    const ch = state.activeCam.channel;
    const img = $("modalImg");
    img.style.display = "block";
    img.src = `/api/live/${ch}?stream=${state.liveQuality}&fps=6&save_photo=1&t=${Date.now()}`;
    $("modalCh").textContent = `CH ${String(ch).padStart(2, "0")}`;
    $("modalTitle").textContent = state.activeCam.name;
    $("modalMeta").textContent =
      `Режим: LIVE (${state.liveQuality.toUpperCase()}) | IP: ${state.activeCam.ip || "—"} | Контрольное фото сохранено в snapshots/YYYY-MM-DD/live/`;
    $("modalIssues").textContent = "Идёт живой поток. Нажмите «Снять фото в архив» в любой момент для дополнительного кадра.";
    return;
  }

  if (mslot === "current") {
    updateModalContent(state.activeCam, `${state.run?.date || "—"} / ${state.run?.slot || "—"}`);
    return;
  }
  if (!state.selectedDate) return;
  const res = await api(`/api/run?date=${encodeURIComponent(state.selectedDate)}&slot=${encodeURIComponent(mslot)}`);
  if (!res.ok || !res.run) {
    showToast(`Слот ${mslot} за ${state.selectedDate} не найден`);
    return;
  }
  const match = (res.run.cameras || []).find((c) => c.channel === state.activeCam.channel);
  if (!match) {
    showToast(`Камера CH${state.activeCam.channel} отсутствует в ${mslot}`);
    return;
  }
  updateModalContent(match, `${res.run.date} / ${mslot}`);
}

async function loadState(preserveSelection = false) {
  const res = await api("/api/state");
  if (!res.ok) {
    showToast(res.error || "Ошибка загрузки состояния");
    return;
  }
  state.data = res;
  if (!preserveSelection || !state.run) {
    state.run = res.run;
    state.selectedDate = res.run?.date || res.dates?.[0]?.date || "";
    state.selectedSlot = res.run?.slot || "morning";
  }
  renderDateSelect();
  document.querySelectorAll("[data-slot]").forEach((b) => {
    b.classList.toggle("active", b.dataset.slot === state.selectedSlot);
  });
  renderTopbar();
  renderCameraGrid();
}

async function loadRun(dateStr, slotStr) {
  if (!dateStr) return;
  const res = await api(`/api/run?date=${encodeURIComponent(dateStr)}&slot=${encodeURIComponent(slotStr)}`);
  if (!res.ok) {
    showToast(res.error || `Нет снимков за ${dateStr} (${slotStr})`);
    return;
  }
  state.run = res.run;
  state.selectedDate = dateStr;
  state.selectedSlot = slotStr;
  renderTopbar();
  renderCameraGrid();
}

function renderFormattedText(container, text) {
  const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  const lines = String(text || "").split("\n");
  lines.forEach((line, idx) => {
    if (idx > 0) container.appendChild(document.createElement("br"));
    let last = 0;
    for (const m of line.matchAll(tokenRe)) {
      if (m.index > last) {
        container.appendChild(document.createTextNode(line.slice(last, m.index)));
      }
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
    if (last < line.length) {
      container.appendChild(document.createTextNode(line.slice(last)));
    }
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
  if (role === "assistant") {
    renderFormattedText(body, text);
  } else {
    body.textContent = text;
  }
  el.appendChild(body);
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;
  return el;
}

async function sendChat(text) {
  const msg = text.trim();
  if (!msg) return;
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

  const reply = res.reply || res.error || "Нет ответа от модели.";
  appendChatMessage("assistant", reply, res.tool_calls || []);
  state.chatHistory.push({ role: "user", content: msg }, { role: "assistant", content: reply });
  if (state.chatHistory.length > 16) {
    state.chatHistory = state.chatHistory.slice(-16);
  }
}

async function openSettings() {
  const res = await api("/api/config");
  if (!res.ok) {
    showToast(res.error || "Не удалось загрузить настройки");
    return;
  }
  const cfg = res.config;
  $("cfgHost").value = cfg.nvr?.host || "";
  $("cfgUser").value = cfg.nvr?.username || "admin";
  $("cfgPort").value = cfg.nvr?.port ?? 80;
  $("cfgRtspPort").value = cfg.nvr?.rtsp_port ?? 554;
  $("cfgPass").value = cfg.nvr?.password_set ? "***" : "";
  $("cfgStream").value = cfg.nvr?.snapshot_stream || "main";
  $("cfgHttps").checked = !!cfg.nvr?.use_https;
  $("cfgMorning").value = cfg.schedule?.morning || "08:30";
  $("cfgEvening").value = cfg.schedule?.evening || "20:30";

  const sel = $("cfgModel");
  sel.innerHTML = "";
  const models = state.data?.llm?.available_models || [];
  const curModel = cfg.llm?.model || "huihui_ai/qwen3-abliterated:8b";
  const allModels = models.includes(curModel) ? models : [curModel, ...models];
  for (const m of allModels) {
    const opt = document.createElement("option");
    opt.value = m;
    opt.textContent = m;
    sel.appendChild(opt);
  }
  sel.value = curModel;

  const tasks = state.data?.schedule?.tasks || {};
  const lines = Object.entries(tasks).map(([k, v]) => `${k}: ${v.installed ? `установлена (след: ${v.next_run || "-"})` : "не установлена"}`);
  $("schedStatusBox").textContent = lines.join(" | ");
  $("settingsMsg").textContent = "";
  $("settingsDrawer").classList.remove("hidden");
}

function wireEvents() {
  document.querySelectorAll("[data-close]").forEach((el) => {
    el.addEventListener("click", () => {
      if (el.dataset.close === "camModal") {
        closeCamModal();
      } else {
        $(el.dataset.close).classList.add("hidden");
      }
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("camModal").classList.contains("hidden")) {
      closeCamModal();
    }
  });

  $("btnLiveWall").addEventListener("click", toggleLiveWall);
  $("btnLiveQuality").addEventListener("click", () => {
    state.liveQuality = state.liveQuality === "sub" ? "main" : "sub";
    $("btnLiveQuality").textContent = state.liveQuality.toUpperCase();
    if (state.modalSlot === "live") switchModalSlot("live");
  });

  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.filter = btn.dataset.filter;
      document.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderCameraGrid();
    });
  });

  document.querySelectorAll("[data-cols]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.cols = Number(btn.dataset.cols) || 3;
      document.querySelectorAll("[data-cols]").forEach((b) => b.classList.toggle("active", b === btn));
      renderCameraGrid();
    });
  });

  document.querySelectorAll("[data-slot]").forEach((btn) => {
    btn.addEventListener("click", () => {
      stopLiveWall();
      document.querySelectorAll("[data-slot]").forEach((b) => b.classList.toggle("active", b === btn));
      loadRun($("dateSelect").value, btn.dataset.slot);
    });
  });

  $("dateSelect").addEventListener("change", (e) => {
    stopLiveWall();
    loadRun(e.target.value, state.selectedSlot);
  });

  document.querySelectorAll("#modalCompareGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchModalSlot(btn.dataset.mslot));
  });

  document.querySelectorAll(".mobile-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const target = tab.dataset.tab;
      document.querySelectorAll(".mobile-tab").forEach((t) => t.classList.toggle("active", t === tab));
      $("paneCameras").classList.toggle("active-pane", target === "cameras");
      $("paneChat").classList.toggle("active-pane", target === "chat");
    });
  });

  $("btnCaptureAll").addEventListener("click", async () => {
    $("btnCaptureAll").disabled = true;
    showToast("Снимаю кадры со всех камер...");
    const res = await api("/api/capture", { method: "POST", body: JSON.stringify({ slot: "manual" }) });
    $("btnCaptureAll").disabled = false;
    if (!res.ok) {
      showToast(res.error || "Ошибка снимка");
      return;
    }
    showToast(`Готово: OK ${res.summary?.ok || 0}, Проблем ${(res.summary?.warning || 0) + (res.summary?.offline || 0)}`);
    await loadState(false);
  });

  $("btnSettings").addEventListener("click", openSettings);
  $("btnBannerSetup").addEventListener("click", openSettings);

  const openIeAction = async () => {
    const res = await api("/api/open-ie", { method: "POST", body: "{}" });
    showToast(res.ok ? `Открыто в Internet Explorer: ${res.url}` : res.error || "Не удалось открыть IE");
  };
  $("btnOpenIe").addEventListener("click", openIeAction);
  $("btnDrawerIe").addEventListener("click", openIeAction);

  $("btnRecaptureOne").addEventListener("click", async () => {
    if (!state.activeCam) return;
    const wasLive = state.modalSlot === "live";
    const res = await api("/api/capture", {
      method: "POST",
      body: JSON.stringify({ channel: state.activeCam.channel, slot: "manual" }),
    });
    if (!res.ok) {
      showToast(res.error || "Ошибка сохранения фото");
      return;
    }
    showToast(`Фото CH ${state.activeCam.channel} сохранено в папку ${res.date}/manual`);
    await loadState(true);
    if (!wasLive) {
      const updated = (state.run?.cameras || []).find((c) => c.channel === state.activeCam.channel);
      if (updated) openCamModal(updated);
    }
  });

  $("btnDiagCam").addEventListener("click", async () => {
    if (!state.activeCam) return;
    const host = state.activeCam.ip || state.run?.host || "";
    const res = await api("/api/diagnose", {
      method: "POST",
      body: JSON.stringify({ host, channel: state.activeCam.channel }),
    });
    if (!res.ok && res.error) {
      showToast(res.error);
      return;
    }
    const ports = Object.entries(res.ports || {})
      .map(([p, v]) => `${p}:${v.open ? "OPEN" : "CLOSED"}`)
      .join(" ");
    showToast(`Ping: ${res.ping_ok ? "OK" : "FAIL"} | ${ports}`);
  });

  $("btnAskAboutCam").addEventListener("click", () => {
    if (!state.activeCam) return;
    const ch = state.activeCam.channel;
    const name = state.activeCam.name;
    $("camModal").classList.add("hidden");
    const chatTab = document.querySelector('.mobile-tab[data-tab="chat"]');
    if (chatTab && getComputedStyle($("paneChat")).display === "none") chatTab.click();
    sendChat(`Проверь камеру CH ${ch} (${name}): что с ней сейчас и как устранить проблему, если она есть?`);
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

  $("settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      nvr: {
        host: $("cfgHost").value.trim(),
        username: $("cfgUser").value.trim() || "admin",
        port: Number($("cfgPort").value) || 80,
        rtsp_port: Number($("cfgRtspPort").value) || 554,
        password: $("cfgPass").value,
        snapshot_stream: $("cfgStream").value,
        use_https: $("cfgHttps").checked,
      },
      schedule: {
        morning: $("cfgMorning").value || "08:30",
        evening: $("cfgEvening").value || "20:30",
      },
      llm: {
        model: $("cfgModel").value,
      },
      test_connection: true,
    };
    $("settingsMsg").textContent = "Сохраняю и проверяю подключение...";
    const res = await api("/api/config", { method: "POST", body: JSON.stringify(payload) });
    if (!res.ok) {
      $("settingsMsg").textContent = res.error || "Ошибка сохранения";
      return;
    }
    const t = res.test;
    $("settingsMsg").textContent = t
      ? t.ok
        ? `Подключено: ${t.device_name || t.model || "Hikvision NVR"}`
        : `Сохранено, но NVR не отвечает: ${t.error}`
      : "Настройки сохранены.";
    await loadState(false);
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
    openSettings();
  });

  $("btnRemoveSched").addEventListener("click", async () => {
    const res = await api("/api/schedule", { method: "POST", body: JSON.stringify({ action: "remove" }) });
    showToast(res.ok ? "Задачи Планировщика удалены" : "Ошибка удаления задач");
    await loadState(true);
    openSettings();
  });

  $("btnTestToast").addEventListener("click", async () => {
    const res = await api("/api/test-toast", { method: "POST", body: "{}" });
    showToast(res.ok ? "Уведомление Windows отправлено" : res.error || "Ошибка Toast");
  });
}

document.addEventListener("DOMContentLoaded", () => {
  wireEvents();
  loadState(false);
});
