(() => {
  const LANG_LABELS = { en: "English (EN)", zh: "中文 (ZH)", de: "Deutsch (DE)", ja: "日本語 (JA)" };
  const EVENT_LABELS = {
    welcome: "始发欢迎",
    next: "下一站出发",
    approach: "即将到站",
    arrive: "已到达",
    approach_terminal: "终点站预告",
    arrive_terminal: "终点站到达",
    depart: "起步提醒",
    refuel: "临时停车加油",
    custom: "自定义广播",
  };
  const ALL_LANGS = ["en", "zh", "de", "ja"];

  const state = {
    data: null,
    target: "pc", // "pc" | "browser"
    previewLang: "all",
    voicesByEngine: {},
    lastVolumeBeforeMute: 120,
    unsaved: false,
    browserPlayId: 0,
    browserAudio: null,
    browserAbort: null,
    browserSpeaking: null,
    draggingSlider: false,
    routeStopsSignature: "",
    stationSearchQuery: "",
    settingsSignature: "",
    voiceSelectSignature: "",
  };

  const $ = (id) => document.getElementById(id);

  let toastTimer = null;
  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 2600);
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const payload = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(payload.error || `请求失败 (${res.status})`);
    return payload;
  }

  function escapeHtml(str) {
    return String(str ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function parseRatePct(val) {
    if (typeof val === "number") return val * 5;
    const m = String(val || "0%").trim().match(/^([+-]?)(\d+)%$/);
    if (!m) return 0;
    return (m[1] === "-" ? -1 : 1) * parseInt(m[2], 10);
  }

  function formatRatePct(num) {
    const n = Math.round(Number(num) || 0);
    return `${n >= 0 ? "+" : ""}${n}%`;
  }

  function sleep(ms, playId) {
    return new Promise((resolve) => {
      const t = setTimeout(resolve, ms);
      const check = setInterval(() => {
        if (playId !== state.browserPlayId) {
          clearTimeout(t);
          clearInterval(check);
          resolve();
        }
      }, 60);
      setTimeout(() => clearInterval(check), ms + 80);
    });
  }

  function stopBrowserAudio() {
    state.browserPlayId += 1;
    if (state.browserAbort) {
      try { state.browserAbort.abort(); } catch {}
      state.browserAbort = null;
    }
    if (state.browserAudio) {
      try { state.browserAudio.pause(); } catch {}
      state.browserAudio = null;
    }
    state.browserSpeaking = null;
    renderNowPlaying();
  }

  function playBlobInBrowser(blob, playId) {
    return new Promise((resolve, reject) => {
      if (playId !== state.browserPlayId) return resolve();
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      state.browserAudio = audio;
      const cleanup = () => {
        URL.revokeObjectURL(url);
        if (state.browserAudio === audio) state.browserAudio = null;
      };
      audio.onended = () => { cleanup(); resolve(); };
      audio.onerror = () => { cleanup(); reject(new Error("浏览器音频播放失败")); };
      audio.play().catch((err) => { cleanup(); reject(err); });
    });
  }

  async function playPreviewInBrowser(payload) {
    stopBrowserAudio();
    const playId = state.browserPlayId;
    const controller = new AbortController();
    state.browserAbort = controller;
    const { signal } = controller;
    try {
      const preview = await apiJson("/api/preview", {
        method: "POST",
        body: JSON.stringify(payload),
        signal,
      });
      if (playId !== state.browserPlayId) return;
      if (!preview.utterances || !preview.utterances.length) return;

      // Prefetch chime, post alert, & all languages in parallel; play chime only after synthesis succeeds.
      const chimePromise = preview.chime_enabled
        ? fetch("/api/audio/chime", { signal })
            .then((res) => (res.status === 200 ? res.blob() : null))
            .catch(() => null)
        : Promise.resolve(null);

      const postAudioPromise = preview.post_audio_url
        ? fetch(preview.post_audio_url, { signal })
            .then((res) => (res.status === 200 ? res.blob() : null))
            .catch(() => null)
        : Promise.resolve(null);

      const jobs = preview.utterances.map((utt) => {
        const job = { utt, done: false, blob: null, error: null, promise: null };
        job.promise = fetch("/api/audio/synthesize", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            language: utt.language,
            text: utt.text,
            rate_offset: utt.rate_offset || 0,
          }),
          signal,
        })
          .then(async (res) => {
            if (!res.ok) {
              const err = await res.json().catch(() => ({}));
              throw new Error(err.error || "音频合成失败");
            }
            job.blob = await res.blob();
          })
          .catch((err) => {
            job.error = err;
          })
          .finally(() => {
            job.done = true;
          });
        return job;
      });

      let chimePlayed = false;
      for (let i = 0; i < jobs.length; i++) {
        if (playId !== state.browserPlayId) return;
        const job = jobs[i];
        const utt = job.utt;
        if (!job.done) {
          state.browserSpeaking = { phase: "synthesizing", language: utt.language, text: utt.text };
          renderNowPlaying();
        }
        await job.promise;
        if (playId !== state.browserPlayId) return;
        if (job.error) {
          if (job.error.name === "AbortError") return;
          throw job.error;
        }

        if (!chimePlayed && preview.chime_enabled) {
          chimePlayed = true;
          const chimeBlob = await chimePromise;
          if (playId !== state.browserPlayId) return;
          if (chimeBlob) {
            state.browserSpeaking = { phase: "chime", language: utt.language, text: "广播提示音..." };
            renderNowPlaying();
            await playBlobInBrowser(chimeBlob, playId);
            if (playId !== state.browserPlayId) return;
            if (preview.chime_gap_ms > 0) await sleep(preview.chime_gap_ms, playId);
          }
        }

        if (playId !== state.browserPlayId) return;
        state.browserSpeaking = { phase: "playing", language: utt.language, text: utt.text };
        renderNowPlaying();
        await playBlobInBrowser(job.blob, playId);
        if (playId !== state.browserPlayId) return;
        if (i < jobs.length - 1 && preview.gap_ms > 0) {
          await sleep(preview.gap_ms, playId);
        }
      }

      if (preview.post_audio_url && playId === state.browserPlayId) {
        const postBlob = await postAudioPromise;
        if (playId !== state.browserPlayId) return;
        if (postBlob) {
          if (preview.post_audio_gap_ms > 0) await sleep(preview.post_audio_gap_ms, playId);
          if (playId !== state.browserPlayId) return;
          state.browserSpeaking = {
            phase: "alert",
            language: "PA",
            text: preview.post_audio_label || "起步提示音...",
          };
          renderNowPlaying();
          await playBlobInBrowser(postBlob, playId);
        }
      }
    } catch (err) {
      if (err?.name !== "AbortError" && playId === state.browserPlayId) {
        showToast(`试听失败：${err.message}`);
      }
    } finally {
      if (state.browserAbort === controller) {
        try { controller.abort(); } catch {}
        state.browserAbort = null;
      }
      if (playId === state.browserPlayId) {
        state.browserSpeaking = null;
        renderNowPlaying();
      }
    }
  }

  async function playChimeOnly() {
    if (state.target === "browser") {
      stopBrowserAudio();
      const playId = state.browserPlayId;
      try {
        const res = await fetch("/api/audio/chime");
        if (res.status !== 200) return showToast("提示音当前已关闭或音量为 0");
        await playBlobInBrowser(await res.blob(), playId);
      } catch (err) {
        showToast(`提示音试听失败：${err.message}`);
      }
      return;
    }
    // Always audition chime directly in current device so user hears it immediately.
    stopBrowserAudio();
    const playId = state.browserPlayId;
    try {
      const res = await fetch("/api/audio/chime");
      if (res.status !== 200) return showToast("提示音当前已关闭或音量为 0");
      await playBlobInBrowser(await res.blob(), playId);
    } catch (err) {
      showToast(`提示音试听失败：${err.message}`);
    }
  }

  async function triggerAnnouncement(payload, forceTarget = null) {
    const target = forceTarget || state.target;
    if (target === "browser") {
      await playPreviewInBrowser(payload);
      return;
    }
    try {
      await apiJson("/api/announce", { method: "POST", body: JSON.stringify(payload) });
      showToast("已发送到电脑播报");
      fetchState();
      setTimeout(fetchState, 150);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function patchSettings(patch, quiet = false) {
    try {
      const next = await apiJson("/api/settings", { method: "POST", body: JSON.stringify(patch) });
      state.data = next;
      state.unsaved = true;
      renderAll();
      refreshPreviewBox();
      if (!quiet) showToast("设置已实时生效");
    } catch (err) {
      showToast(`设置失败：${err.message}`);
    }
  }

  function renderNowPlaying() {
    const bar = $("now-playing-bar");
    const stopBtn = $("btn-stop-all");
    const pc = state.data?.playback;
    const active = state.browserSpeaking
      ? { source: "本机试听", ...state.browserSpeaking }
      : (pc?.speaking && pc.now_playing ? { source: "电脑播报", ...pc.now_playing } : null);

    if (!active) {
      bar.classList.add("hidden");
      stopBtn.classList.remove("pulsing");
      return;
    }
    bar.classList.remove("hidden");
    stopBtn.classList.add("pulsing");
    const phaseMap = { synthesizing: "合成中", chime: "提示音", playing: "播报中", alert: "提示音" };
    $("now-playing-title").textContent = `${active.source} · ${phaseMap[active.phase] || "播报中"} [${active.language}]`;
    $("now-playing-detail").textContent = active.text || "";
  }

  function renderHeaderAndQuickBar() {
    const d = state.data;
    if (!d) return;
    const t = d.telemetry;
    const s = d.settings;

    const dot = $("status-dot");
    dot.className = "dot " + (
      t.active ? (t.state === "paused" ? "dot-warn" : "dot-live")
      : (t.connected ? "dot-warn" : "dot-idle")
    );
    $("status-label").textContent = t.state_label;
    $("engine-badge").textContent = s.tts_engine === "edge" ? "Edge Neural" : "Windows SAPI";

    if (!state.draggingSlider) {
      $("volume-slider").value = s.volume;
    }
    $("volume-readout").textContent = `${s.volume}%`;
    $("btn-mute").textContent = s.volume === 0 ? "🔇" : "🔊";
    if (s.volume > 0) state.lastVolumeBeforeMute = s.volume;

    const chimeBtn = $("btn-quick-chime");
    chimeBtn.classList.toggle("active", Boolean(s.chime.enabled));
    chimeBtn.textContent = s.chime.enabled ? `🔔 提示音：开 (${s.chime.volume}%)` : "🔕 提示音：关";

    document.querySelectorAll(".quick-audio .chip").forEach((chip) => {
      chip.classList.toggle("active", Number(chip.dataset.vol) === s.volume);
    });

    if (!d.playback.pc_available && state.target === "pc") {
      state.target = "browser";
      syncTargetButtons();
    }
    $("target-pc").disabled = !d.playback.pc_available;
    $("btn-preview-pc").disabled = !d.playback.pc_available;
    $("btn-custom-pc").disabled = !d.playback.pc_available;

    renderNowPlaying();
  }

  function syncTargetButtons() {
    $("target-pc").classList.toggle("active", state.target === "pc");
    $("target-browser").classList.toggle("active", state.target === "browser");
  }

  function renderRouteTab() {
    const d = state.data;
    if (!d) return;
    const t = d.telemetry;
    const pw = d.playback.prewarm;

    $("metric-stage").textContent = t.active ? `${t.stage + 1} / ${t.count}` : "--";
    $("metric-speed").textContent = t.speed_kmh !== null ? `${t.speed_kmh} km/h` : "-- km/h";
    $("metric-distance").textContent = t.distance_m !== null ? `${t.distance_m} m` : "-- m";
    if (pw.total > 0) {
      $("metric-prewarm").textContent = pw.running ? `${pw.ready}/${pw.total} 合成中` : `${pw.ready}/${pw.total} 就绪`;
    } else {
      $("metric-prewarm").textContent = d.settings.prewarm ? "待接单" : "已关闭";
    }
    $("btn-prewarm").disabled = !d.playback.pc_available;

    $("route-title").textContent = d.route.title;
    $("route-subtitle").textContent = d.route.is_live
      ? "实时游戏线路 · 点击站点按钮可立即预览或补播"
      : "当前无进行中客运任务，已展示模拟线路供试听预览";

    const stops = d.route.stops;
    const terminalStop = stops[stops.length - 1];
    const timeline = $("route-timeline");
    const html = stops.map((stop) => {
      const roleMap = { origin: "始发站", intermediate: "途经站", terminal: "终点站" };
      const statusMap = { origin: "起点", arrived: "已到达", active: "下一目标", upcoming: "待经过" };
      const pillClass = stop.status === "arrived" ? "pill-ok" : (stop.status === "active" ? "pill-warn" : "pill-subtle");
      const locLine = ALL_LANGS.map((l) => stop.localized[l]).filter((v, i, a) => v && a.indexOf(v) === i).join(" · ");
      const coordBadge = stop.has_coords === null ? "" : (
        stop.has_coords
          ? `<span class="pill pill-ok">有坐标</span>`
          : `<span class="pill pill-warn">无坐标</span>`
      );

      let actions = "";
      if (stop.role !== "origin") {
        const isFirstLeg = stop.stage === 0;
        const isTerminal = stop.role === "terminal";
        const depEvent = isFirstLeg ? "welcome" : "next";
        const depLabel = isFirstLeg ? "始发欢迎" : "发车下一站";
        const appEvent = isTerminal ? "approach_terminal" : "approach";
        const arrEvent = isTerminal ? "arrive_terminal" : "arrive";
        const dataAttrs = `data-stop-id="${escapeHtml(stop.id)}" data-stop-name="${escapeHtml(stop.name)}" data-term-id="${escapeHtml(terminalStop.id)}" data-term-name="${escapeHtml(terminalStop.name)}"`;
        actions = `
          <div class="stop-actions">
            <button class="stop-btn" data-event="${depEvent}" ${dataAttrs} type="button">▶ ${depLabel}</button>
            <button class="stop-btn" data-event="${appEvent}" ${dataAttrs} type="button">▶ 即将到站</button>
            <button class="stop-btn" data-event="${arrEvent}" ${dataAttrs} type="button">▶ 已到达</button>
          </div>
        `;
      }

      return `
        <div class="stop-item ${stop.status}">
          <div class="stop-rail"><span class="stop-node"></span><span class="stop-line"></span></div>
          <div class="stop-body">
            <div class="stop-head">
              <span class="stop-name">${escapeHtml(stop.name)}</span>
              <div class="stop-badges">
                <span class="pill pill-subtle">${roleMap[stop.role] || ""}</span>
                <span class="pill ${pillClass}">${statusMap[stop.status] || ""}</span>
                ${coordBadge}
              </div>
            </div>
            <div class="stop-langs">${escapeHtml(locLine)}</div>
            ${actions}
          </div>
        </div>
      `;
    }).join("");
    timeline.innerHTML = html;

    // History
    const hist = d.history || [];
    $("history-count").textContent = `${hist.length} 条`;
    if (!hist.length) {
      $("history-list").innerHTML = `<div class="empty">暂无播报记录，可在上方点击站点或切换至“试听与广播”测试。</div>`;
    } else {
      $("history-list").innerHTML = hist.slice(0, 15).map((item) => `
        <div class="history-item">
          <div class="history-head">
            <div>
              <span class="pill pill-subtle">${escapeHtml(EVENT_LABELS[item.event] || item.event)}</span>
              <strong>${escapeHtml(item.stop_name || item.stop_id)}</strong>
              ${item.source === "manual_ui" ? `<span class="pill pill-warn">手动</span>` : ""}
            </div>
            <span class="mono muted">${escapeHtml(item.time)}</span>
          </div>
          <div class="history-lines">
            ${(item.utterances || []).map((u) => `<div><span class="lang-tag">${escapeHtml(u.language)}</span>${escapeHtml(u.text)}</div>`).join("")}
          </div>
        </div>
      `).join("");
    }
  }

  function populatePreviewStops(force = false) {
    const d = state.data;
    if (!d) return;
    const query = (state.stationSearchQuery || "").trim().toLowerCase();
    const routeOptions = [];
    const dictOptions = [];
    const seen = new Set();
    for (const stop of d.route.stops) {
      if (stop.role === "origin" || seen.has(stop.id)) continue;
      seen.add(stop.id);
      const searchText = [stop.id, stop.name, ...ALL_LANGS.map((l) => stop.localized[l] || "")].join(" ").toLowerCase();
      routeOptions.push({ id: stop.id, label: `[线路] ${stop.name} · ${stop.localized.en}`, name: stop.name, searchText });
    }
    for (const st of d.stations || []) {
      if (seen.has(st.id)) continue;
      seen.add(st.id);
      const searchText = [st.id, ...ALL_LANGS.map((l) => st.localized[l] || "")].join(" ").toLowerCase();
      dictOptions.push({ id: st.id, label: `${st.localized.zh} · ${st.localized.en} (${st.id})`, name: st.localized.zh, searchText });
    }
    $("station-count").textContent = String(routeOptions.length + dictOptions.length);

    const sig = `${query}|${routeOptions.map((o) => o.id).join(",")}|${dictOptions.length}`;
    if (!force && sig === state.routeStopsSignature) return;
    state.routeStopsSignature = sig;

    const filterFn = (o) => !query || o.searchText.includes(query);
    const matchedRoute = routeOptions.filter(filterFn);
    const matchedDict = dictOptions.filter(filterFn);
    const matchedIds = new Set([...matchedRoute, ...matchedDict].map((o) => o.id));

    const renderGroup = (label, items) => items.length
      ? `<optgroup label="${escapeHtml(label)}">${items.map((o) => `<option value="${escapeHtml(o.id)}" data-name="${escapeHtml(o.name)}">${escapeHtml(o.label)}</option>`).join("")}</optgroup>`
      : "";

    const html = (renderGroup("当前线路站点", matchedRoute) + renderGroup(`词典城市与景点 (${matchedDict.length})`, matchedDict))
      || `<option value="">未找到匹配站点</option>`;

    const prevStop = $("preview-stop").value;
    const prevTerm = $("preview-terminal").value;
    $("preview-stop").innerHTML = html;
    $("preview-terminal").innerHTML = html;

    const allMatched = [...matchedRoute, ...matchedDict];
    if (prevStop && matchedIds.has(prevStop)) $("preview-stop").value = prevStop;
    else if (allMatched[0]) $("preview-stop").value = allMatched[0].id;

    if (prevTerm && matchedIds.has(prevTerm)) $("preview-terminal").value = prevTerm;
    else if (allMatched[1]) $("preview-terminal").value = allMatched[1].id;
    else if (allMatched[0]) $("preview-terminal").value = allMatched[0].id;

    refreshPreviewBox();
  }

  function currentPreviewPayload() {
    const stopSel = $("preview-stop");
    const termSel = $("preview-terminal");
    const payload = {
      event: $("preview-event").value,
      stop_id: stopSel.value || "alpha",
      stop_name: stopSel.selectedOptions[0]?.dataset.name || stopSel.value || "科隆",
      terminal_id: termSel.value || "beta",
      terminal_name: termSel.selectedOptions[0]?.dataset.name || termSel.value || "杜塞尔多夫",
    };
    if (state.previewLang !== "all") payload.languages = [state.previewLang];
    return payload;
  }

  async function refreshPreviewBox() {
    if (!state.data) return;
    try {
      const res = await apiJson("/api/preview", {
        method: "POST",
        body: JSON.stringify(currentPreviewPayload()),
      });
      const linesHtml = res.utterances.map((u) => `
        <div class="script-line">
          <div class="script-line-head">
            <div>
              <span class="lang-tag">${escapeHtml(u.language)}</span>
              ${u.rate_offset ? `<span class="pill pill-warn">语速 ${u.rate_offset > 0 ? "+" : ""}${escapeHtml(u.rate_offset)}%</span>` : ""}
            </div>
            <span class="pill ${u.cached ? "pill-ok" : "pill-subtle"}">${u.cached ? "已缓存 · 零延迟" : "首次需合成"}</span>
          </div>
          <div>${escapeHtml(u.text)}</div>
        </div>
      `).join("");
      const postHintHtml = res.post_audio_label
        ? `<div class="script-line"><div class="script-line-head"><span class="lang-tag">PA</span><span class="pill pill-ok">播报后自动鸣响</span></div><div>${escapeHtml(res.post_audio_label)}（7 声“嘟”音 · 5 秒）</div></div>`
        : "";
      $("preview-script-box").innerHTML = linesHtml + postHintHtml;
    } catch (err) {
      $("preview-script-box").innerHTML = `<div class="empty">${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadVoices(engine, refresh = false) {
    if (!refresh && state.voicesByEngine[engine]) {
      renderVoiceRows();
      return;
    }
    try {
      const res = await apiJson(`/api/voices?engine=${encodeURIComponent(engine)}&refresh=${refresh ? 1 : 0}`);
      state.voicesByEngine[engine] = res.voices || [];
      renderVoiceRows();
    } catch (err) {
      showToast(`获取音色列表失败：${err.message}`);
    }
  }

  function renderSettingsTab() {
    const d = state.data;
    if (!d) return;
    const s = d.settings;

    document.querySelectorAll("#style-grid .style-card").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.style === s.style);
    });

    const sig = JSON.stringify([s.languages, s.chime, s.gap_ms, s.tts_engine, s.fallback_engine, s.prewarm, d.last_saved, state.unsaved]);
    if (sig !== state.settingsSignature) {
      state.settingsSignature = sig;
      const enabledSet = new Set(s.languages);
      const ordered = [...s.languages, ...ALL_LANGS.filter((l) => !enabledSet.has(l))];
      $("lang-order-list").innerHTML = ordered.map((lang, idx) => {
        const enabled = enabledSet.has(lang);
        const activeIdx = s.languages.indexOf(lang);
        return `
          <div class="lang-order-row">
            <label class="lang-order-left">
              <input type="checkbox" data-lang-toggle="${lang}" ${enabled ? "checked" : ""} />
              <span>${LANG_LABELS[lang]}</span>
            </label>
            <div class="lang-order-btns">
              <button class="btn-mini" data-lang-move="${lang}" data-dir="-1" ${!enabled || activeIdx <= 0 ? "disabled" : ""} type="button">↑</button>
              <button class="btn-mini" data-lang-move="${lang}" data-dir="1" ${!enabled || activeIdx < 0 || activeIdx >= s.languages.length - 1 ? "disabled" : ""} type="button">↓</button>
            </div>
          </div>
        `;
      }).join("");

      $("setting-chime-enabled").checked = Boolean(s.chime.enabled);
      $("setting-prewarm").checked = Boolean(s.prewarm);
      if (!state.draggingSlider) {
        $("setting-chime-volume").value = s.chime.volume;
        $("setting-gap-ms").value = s.gap_ms;
      }
      $("chime-vol-readout").textContent = `${s.chime.volume}%`;
      $("gap-readout").textContent = `${s.gap_ms} ms`;
      $("setting-engine").value = s.tts_engine;
      $("setting-fallback").value = s.fallback_engine;
      $("save-status").textContent = state.unsaved
        ? "有未保存修改（已实时生效）"
        : (d.last_saved ? `上次保存：${d.last_saved}` : "修改即时生效");
    }

    renderVoiceRows();
  }

  function renderVoiceRows() {
    const d = state.data;
    if (!d) return;
    const s = d.settings;
    const engine = s.tts_engine;
    const voiceList = state.voicesByEngine[engine];
    const sig = JSON.stringify([engine, s.effective_voices, s.sapi_voices, s.effective_rates, voiceList ? voiceList.length : -1]);
    if (sig === state.voiceSelectSignature || state.draggingSlider) return;
    state.voiceSelectSignature = sig;

    $("voice-rows").innerHTML = ALL_LANGS.map((lang) => {
      const currentVoice = engine === "edge"
        ? (s.effective_voices?.[lang] || "")
        : ((s.sapi_voices && s.sapi_voices[lang]) || "");
      const ratePct = parseRatePct(s.effective_rates?.[lang] || "0%");
      const langVoices = (voiceList || []).filter((v) => v.language === lang);

      let optionsHtml = "";
      if (!voiceList) {
        optionsHtml = `<option value="${escapeHtml(currentVoice)}">${escapeHtml(currentVoice || "加载音色中...")}</option>`;
      } else if (engine === "sapi") {
        optionsHtml = `<option value="">自动匹配本机音色</option>` + langVoices.map((v) =>
          `<option value="${escapeHtml(v.name)}" ${v.name === currentVoice ? "selected" : ""}>${escapeHtml(v.name)} (${escapeHtml(v.culture)})</option>`
        ).join("");
      } else {
        const hasCur = langVoices.some((v) => v.name === currentVoice);
        if (currentVoice && !hasCur) {
          optionsHtml += `<option value="${escapeHtml(currentVoice)}" selected>${escapeHtml(currentVoice)}</option>`;
        }
        optionsHtml += langVoices.map((v) =>
          `<option value="${escapeHtml(v.name)}" ${v.name === currentVoice ? "selected" : ""}>${escapeHtml(v.name)} · ${escapeHtml(v.gender || v.culture)}</option>`
        ).join("");
      }

      return `
        <div class="voice-card">
          <div class="voice-card-head">
            <strong>${LANG_LABELS[lang]}</strong>
            <div style="display:flex;gap:6px;">
              <button class="btn-mini" data-test-lang="${lang}" data-test-target="browser" type="button">📱 本机试听</button>
              <button class="btn-mini" data-test-lang="${lang}" data-test-target="pc" ${!d.playback.pc_available ? "disabled" : ""} type="button">🔊 电脑试听</button>
            </div>
          </div>
          <div class="voice-controls">
            <select data-voice-lang="${lang}">${optionsHtml}</select>
            <div class="rate-box">
              <span>语速：<strong class="mono" data-rate-readout="${lang}">${formatRatePct(ratePct)}</strong></span>
              <input type="range" min="-30" max="30" step="2" value="${Math.max(-30, Math.min(30, ratePct))}" data-rate-lang="${lang}" />
            </div>
          </div>
        </div>
      `;
    }).join("");
  }

  function renderAll() {
    renderHeaderAndQuickBar();
    renderRouteTab();
    populatePreviewStops();
    renderSettingsTab();
  }

  async function fetchState() {
    try {
      const next = await apiJson("/api/state");
      const prevEngine = state.data?.settings?.tts_engine;
      state.data = next;
      renderAll();
      if (prevEngine !== next.settings.tts_engine) {
        loadVoices(next.settings.tts_engine);
      }
    } catch {
      $("status-dot").className = "dot dot-idle";
      $("status-label").textContent = "与主机连接断开，正在重连...";
    }
  }

  // Event bindings
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      $(`panel-${tab.dataset.tab}`).classList.add("active");
      if (tab.dataset.tab === "preview") refreshPreviewBox();
      if (tab.dataset.tab === "settings" && state.data) loadVoices(state.data.settings.tts_engine);
    });
  });

  $("btn-stop-all").addEventListener("click", async () => {
    stopBrowserAudio();
    try {
      await apiJson("/api/stop", { method: "POST", body: "{}" });
      showToast("已停止当前播报");
      fetchState();
    } catch (err) {
      showToast(err.message);
    }
  });

  let volDebounce = null;
  $("volume-slider").addEventListener("input", (e) => {
    state.draggingSlider = true;
    const val = Number(e.target.value);
    $("volume-readout").textContent = `${val}%`;
    clearTimeout(volDebounce);
    volDebounce = setTimeout(() => {
      state.draggingSlider = false;
      patchSettings({ volume: val }, true);
    }, 150);
  });
  $("volume-slider").addEventListener("change", (e) => {
    state.draggingSlider = false;
    clearTimeout(volDebounce);
    patchSettings({ volume: Number(e.target.value) }, true);
  });

  $("btn-mute").addEventListener("click", () => {
    const cur = state.data?.settings?.volume ?? 120;
    const next = cur === 0 ? (state.lastVolumeBeforeMute || 120) : 0;
    patchSettings({ volume: next }, true);
  });

  document.querySelectorAll(".quick-audio .chip").forEach((chip) => {
    chip.addEventListener("click", () => patchSettings({ volume: Number(chip.dataset.vol) }, true));
  });

  $("btn-quick-chime").addEventListener("click", () => {
    const cur = Boolean(state.data?.settings?.chime?.enabled);
    patchSettings({ chime: { enabled: !cur } });
  });

  $("btn-quick-depart").addEventListener("click", () => triggerAnnouncement({ event: "depart" }));
  $("btn-quick-refuel").addEventListener("click", () => triggerAnnouncement({ event: "refuel" }));

  $("target-pc").addEventListener("click", () => { state.target = "pc"; syncTargetButtons(); });
  $("target-browser").addEventListener("click", () => { state.target = "browser"; syncTargetButtons(); });

  $("btn-prewarm").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/prewarm", { method: "POST", body: "{}" });
      showToast(`已启动后台预合成（共 ${res.total} 条）`);
      fetchState();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("route-timeline").addEventListener("click", (e) => {
    const btn = e.target.closest(".stop-btn");
    if (!btn) return;
    triggerAnnouncement({
      event: btn.dataset.event,
      stop_id: btn.dataset.stopId,
      stop_name: btn.dataset.stopName,
      terminal_id: btn.dataset.termId,
      terminal_name: btn.dataset.termName,
    });
  });

  // Preview tab events
  $("preview-station-search").addEventListener("input", (e) => {
    state.stationSearchQuery = e.target.value;
    populatePreviewStops(true);
  });
  ["preview-event", "preview-stop", "preview-terminal"].forEach((id) => {
    $(id).addEventListener("change", refreshPreviewBox);
  });
  $("preview-lang-chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    state.previewLang = chip.dataset.plang;
    $("preview-lang-chips").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === chip));
    refreshPreviewBox();
  });
  $("btn-preview-pc").addEventListener("click", () => triggerAnnouncement(currentPreviewPayload(), "pc"));
  $("btn-preview-browser").addEventListener("click", () => triggerAnnouncement(currentPreviewPayload(), "browser"));

  document.querySelectorAll(".custom-preset").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("custom-lang").value = btn.dataset.lang;
      $("custom-text").value = btn.dataset.text;
    });
  });
  function customPayload() {
    return { language: $("custom-lang").value, text: $("custom-text").value.trim() };
  }
  $("btn-custom-pc").addEventListener("click", () => triggerAnnouncement(customPayload(), "pc"));
  $("btn-custom-browser").addEventListener("click", () => triggerAnnouncement(customPayload(), "browser"));

  // Settings tab events
  $("style-grid").addEventListener("click", (e) => {
    const card = e.target.closest(".style-card");
    if (!card) return;
    patchSettings({ style: card.dataset.style });
  });

  $("lang-order-list").addEventListener("change", (e) => {
    const box = e.target.closest("[data-lang-toggle]");
    if (!box || !state.data) return;
    const lang = box.dataset.langToggle;
    let langs = [...state.data.settings.languages];
    if (box.checked) {
      if (!langs.includes(lang)) langs.push(lang);
    } else {
      if (langs.length <= 1) {
        box.checked = true;
        return showToast("至少保留一种播报语种");
      }
      langs = langs.filter((l) => l !== lang);
    }
    patchSettings({ languages: langs });
  });

  $("lang-order-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-lang-move]");
    if (!btn || !state.data) return;
    const lang = btn.dataset.langMove;
    const dir = Number(btn.dataset.dir);
    const langs = [...state.data.settings.languages];
    const idx = langs.indexOf(lang);
    const swap = idx + dir;
    if (idx < 0 || swap < 0 || swap >= langs.length) return;
    [langs[idx], langs[swap]] = [langs[swap], langs[idx]];
    patchSettings({ languages: langs });
  });

  $("setting-chime-enabled").addEventListener("change", (e) => {
    patchSettings({ chime: { enabled: e.target.checked } });
  });
  $("setting-prewarm").addEventListener("change", (e) => {
    patchSettings({ prewarm: e.target.checked });
  });
  $("setting-chime-volume").addEventListener("input", (e) => {
    state.draggingSlider = true;
    $("chime-vol-readout").textContent = `${e.target.value}%`;
  });
  $("setting-chime-volume").addEventListener("change", (e) => {
    state.draggingSlider = false;
    patchSettings({ chime: { volume: Number(e.target.value) } });
  });
  $("setting-gap-ms").addEventListener("input", (e) => {
    state.draggingSlider = true;
    $("gap-readout").textContent = `${e.target.value} ms`;
  });
  $("setting-gap-ms").addEventListener("change", (e) => {
    state.draggingSlider = false;
    patchSettings({ gap_ms: Number(e.target.value) });
  });
  $("setting-engine").addEventListener("change", (e) => {
    patchSettings({ tts_engine: e.target.value });
  });
  $("setting-fallback").addEventListener("change", (e) => {
    patchSettings({ fallback_engine: e.target.value });
  });
  $("btn-test-chime").addEventListener("click", playChimeOnly);
  $("btn-refresh-voices").addEventListener("click", () => {
    if (!state.data) return;
    showToast("正在刷新音色列表...");
    loadVoices(state.data.settings.tts_engine, true);
  });

  $("voice-rows").addEventListener("change", (e) => {
    const sel = e.target.closest("[data-voice-lang]");
    if (sel && state.data) {
      const lang = sel.dataset.voiceLang;
      const field = state.data.settings.tts_engine === "edge" ? "voices" : "sapi_voices";
      patchSettings({ [field]: { [lang]: sel.value } });
      return;
    }
    const rateInput = e.target.closest("[data-rate-lang]");
    if (rateInput) {
      state.draggingSlider = false;
      const lang = rateInput.dataset.rateLang;
      patchSettings({ rates: { [lang]: formatRatePct(rateInput.value) } });
    }
  });

  $("voice-rows").addEventListener("input", (e) => {
    const rateInput = e.target.closest("[data-rate-lang]");
    if (!rateInput) return;
    state.draggingSlider = true;
    const lang = rateInput.dataset.rateLang;
    const readout = $("voice-rows").querySelector(`[data-rate-readout="${lang}"]`);
    if (readout) readout.textContent = formatRatePct(rateInput.value);
  });

  $("voice-rows").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-test-lang]");
    if (!btn) return;
    triggerAnnouncement({
      event: "approach",
      stop_id: "alpha",
      stop_name: "科隆",
      terminal_id: "beta",
      terminal_name: "杜塞尔多夫",
      languages: [btn.dataset.testLang],
    }, btn.dataset.testTarget);
  });

  async function saveSettings() {
    try {
      const res = await apiJson("/api/settings/save", { method: "POST", body: "{}" });
      state.unsaved = false;
      if (state.data) state.data.last_saved = res.last_saved;
      state.settingsSignature = "";
      renderSettingsTab();
      showToast("已保存到 coach-settings.json");
    } catch (err) {
      showToast(`保存失败：${err.message}`);
    }
  }
  $("btn-save-settings").addEventListener("click", saveSettings);
  $("btn-save-settings-top").addEventListener("click", saveSettings);

  // Boot & polling
  fetchState();
  setInterval(() => {
    if (!document.hidden) fetchState();
  }, 1000);
})();
