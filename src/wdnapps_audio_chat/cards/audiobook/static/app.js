(function () {
  "use strict";

  const API = "/api/audiobook";
  const OWNER = (function () {
    try {
      let o = sessionStorage.getItem("ab_owner");
      if (!o) {
        o = "ab-" + Math.random().toString(36).slice(2, 10);
        sessionStorage.setItem("ab_owner", o);
      }
      return o;
    } catch (_) {
      return "ab-default";
    }
  })();

  const DEMO_TEXT = {
    audiobook: "夜色沉沉，小镇的灯火一盏盏熄灭。她坐在窗前，望着远处起伏的山影，心里忽然涌上一阵久违的安宁。风从山谷吹来，带着松针和泥土的气息，像是把白天的疲惫轻轻拂去。明天，她打算沿着那条旧石阶一直走到山顶，去看一场很久没有看过的日出。",
    podcast: "主持人：今天请到的是在山区教了二十年书的周老师。周老师您好，先跟听众打个招呼。\n嘉宾：主持人好，各位听众好，我是周屿。\n主持人：这些年乡村教育最大的变化是什么？\n嘉宾：最明显的是孩子们能读到的书变多了，教室里也终于装上了暖气。\n主持人：那还有什么让您头疼的事？\n嘉宾：年轻老师留不住，这一直是最难的题。不过现在不少家长开始主动关心孩子的阅读习惯，周末还会陪孩子一起读书。\n主持人：谢谢周老师，也祝山里的孩子们越来越好。\n嘉宾：谢谢，也祝各位听众听得开心。",
  };

  const st = {
    autoSynth: false,
    jobId: null,
    job: null,
    script: null,
    voices: [],
    emotions: [],
    prosodies: [],
    pollTimer: null,
    lastLoadedScriptKey: "",
    files: [],
    filesLoaded: false,
    timeline: null,
    playerUrl: "",
    activeSentKey: "",
    syncCtx: null,
    uploadChars: 0,
    previewVoice: "",
    brokenPreview: [],
    // 用户是否手动改过旁白音色；没改过则提交 narrator_auto=true，由后端按旁白规则自动选
    narratorTouched: false,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  async function api(path, opts) {
    const o = Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {});
    const res = await fetch(API + path, o);
    let body = null;
    try { body = await res.json(); } catch (_) { body = null; }
    if (!res.ok) {
      const msg = (body && (body.detail || body.error)) || ("HTTP " + res.status);
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return body || {};
  }

  function setHint(text, danger) {
    const el = $("ab-hint");
    if (el) { el.textContent = text; el.classList.toggle("danger", !!danger); }
    const sl = $("ab-status-line");
    if (sl) sl.textContent = text;
  }
  function setError(text) {
    const el = $("ab-error-line");
    if (!el) return;
    if (text) { el.textContent = text; el.classList.remove("hidden"); }
    else { el.textContent = ""; el.classList.add("hidden"); }
  }

  const STATUS_TEXT = {
    created: "已创建", analyzing: "分析脚本中", script_ready: "脚本就绪",
    synthesizing: "合成中", merging: "编码 MP3", done: "完成",
    stopped: "已停止", failed: "失败",
  };

  const VOICE_GROUP_ORDER = ["女声·旁白", "女声·角色", "男声·旁白", "男声·角色", "扩展音色", "我的克隆音色", "其他"];

  function groupedOptionsHtml(items, selected) {
    const opt = (it) => `<option value="${esc(it.id)}"${it.id === selected ? " selected" : ""}>${esc(it.label || it.id)}</option>`;
    if (!items.some((it) => it && it.group)) return items.map(opt).join("");
    const order = VOICE_GROUP_ORDER.slice();
    items.forEach((it) => {
      const g = (it && it.group) || "其他";
      if (order.indexOf(g) < 0) order.push(g);
    });
    return order.map((g) => {
      const gs = items.filter((it) => ((it && it.group) || "其他") === g);
      if (!gs.length) return "";
      return `<optgroup label="${esc(g)}">` + gs.map(opt).join("") + "</optgroup>";
    }).join("");
  }

  function fillSelect(id, items, selected) {
    const el = $(id);
    if (!el) return;
    const ok = items.some((it) => it && it.id === selected);
    el.innerHTML = groupedOptionsHtml(items, ok ? selected : "");
  }

  // 默认音色回落（与后端 _fallback_default_voice / _host_fallback 对齐）：
  // 避开 exclude、优先异性（且 pool!==false）；再退回首个可用音色。
  function pickDefaultVoice(exclude) {
    const all = st.voices.filter((v) => v && v.id);
    if (!all.length) return "";
    const ex = exclude || "";
    const usable = all.filter((v) => v.id !== ex);
    if (!usable.length) return all[0].id;
    const exInfo = ex ? all.find((v) => v.id === ex) : null;
    const g = exInfo ? (exInfo.gender || "") : "";
    const wantG = g === "male" ? "female" : (g === "female" ? "male" : "");
    if (wantG) {
      const hit = usable.find((v) => (v.gender || "") === wantG && v.pool !== false);
      if (hit) return hit.id;
    }
    const hit2 = usable.find((v) => v.pool !== false) || usable[0];
    return hit2.id;
  }

  function voiceOptions() {
    return st.voices.map((v) => ({
      id: v.id, label: v.label || v.id,
      group: v.group || "", preview: v.preview || "",
    }));
  }

  function voicePreviewUrl(voiceId) {
    const v = st.voices.find((x) => x.id === voiceId);
    return (v && v.preview) ? v.preview : "";
  }
  function previewIcon(playing) {
    return playing
      ? '<svg class="ab-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14"/><path d="M16 5v14"/></svg>'
      : '<svg class="ab-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg>';
  }
  function previewBtnVoice(btn) {
    const sel = btn.getAttribute("data-preview-select");
    if (sel) { const el = $(sel); return el ? el.value : ""; }
    const tr = btn.closest ? btn.closest("tr") : null;
    const vs = tr ? tr.querySelector('select[data-role="voice"]') : null;
    return vs ? vs.value : "";
  }
  function syncPreviewButtons() {
    const audio = $("ab-voice-preview-audio");
    const playing = !!(audio && !audio.paused && st.previewVoice);
    document.querySelectorAll("#page-audiobook .ab-preview-btn").forEach((btn) => {
      const vid = previewBtnVoice(btn);
      const ok = !!voicePreviewUrl(vid) && st.brokenPreview.indexOf(vid) < 0;
      btn.classList.toggle("hidden", !ok);
      btn.disabled = !ok;
      const isPlaying = ok && playing && st.previewVoice === vid;
      btn.classList.toggle("is-playing", isPlaying);
      const label = isPlaying ? "暂停试听" : "试听当前音色";
      btn.title = label;
      btn.setAttribute("aria-label", label);
      const flag = isPlaying ? "1" : "0";
      if (btn.getAttribute("data-playing") !== flag) {
        btn.setAttribute("data-playing", flag);
        btn.innerHTML = previewIcon(isPlaying);
      }
    });
  }
  function togglePreview(btn) {
    const audio = $("ab-voice-preview-audio");
    if (!audio) return;
    const vid = previewBtnVoice(btn);
    const url = voicePreviewUrl(vid);
    if (!url) { syncPreviewButtons(); return; }
    if (st.previewVoice === vid && !audio.paused) {
      try { audio.pause(); } catch (_) {}
      syncPreviewButtons();
      return;
    }
    const player = $("ab-player");
    if (player && !player.paused) { try { player.pause(); } catch (_) {} }
    st.previewVoice = vid;
    audio.src = url;
    let pr = null;
    try { pr = audio.play(); } catch (_) {}
    if (pr && typeof pr.catch === "function") {
      pr.catch(() => {
        if (st.brokenPreview.indexOf(vid) < 0) st.brokenPreview.push(vid);
        syncPreviewButtons();
      });
    }
    syncPreviewButtons();
  }
  function emotionOptions() {
    return st.emotions.map((e) => ({ id: e.id, label: e.label || e.id }));
  }

  async function fetchMeta() {
    try { st.voices = (await api("/voices")).voices || []; } catch (_) { st.voices = []; }
    try {
      const m = await api("/emotions");
      st.emotions = m.emotions || [];
      st.prosodies = m.prosodies || [];
    } catch (_) { st.emotions = []; st.prosodies = []; }
    const defNarrator = pickDefaultVoice("");
    const defHostB = pickDefaultVoice(defNarrator);
    fillSelect("ab-narrator-voice", voiceOptions(), defNarrator);
    fillSelect("ab-host-a-voice", voiceOptions(), defNarrator);
    fillSelect("ab-host-b-voice", voiceOptions(), defHostB);
    fillSelect("ab-unified-emotion", emotionOptions(), "contemplation");
    renderEmotionChips();
    syncControls();
    syncPreviewButtons();
  }

  function readForm() {
    return {
      scenario: $("ab-scenario").value,
      input_mode: $("ab-input-mode").value,
      text: $("ab-text").value,
      narrator_voice: $("ab-narrator-voice").value,
      narrator_auto: !st.narratorTouched,
      multi_voice: $("ab-multi-voice").checked,
      emotion_mode: $("ab-emotion-mode").value,
      unified_emotion: $("ab-unified-emotion").value,
      expressiveness: $("ab-expressiveness").value,
      granularity: $("ab-granularity").value,
      run_max_chars: parseInt($("ab-run-max-chars").value || "300", 10),
      host_a_voice: $("ab-host-a-voice").value,
      host_b_voice: $("ab-host-b-voice").value,
      target_minutes: parseInt($("ab-target-minutes").value || "0", 10),
    };
  }

  function writeForm(opts) {
    const set = (id, v) => { const el = $(id); if (el && v !== undefined && v !== null) el.value = String(v); };
    const setChk = (id, v) => { const el = $(id); if (el && v !== undefined) el.checked = !!v; };
    const setVoice = (id, v, exclude) => {
      const el = $(id); if (!el) return "";
      const has = (x) => Array.from(el.options).some((o) => o.value === x);
      const s = String(v || "");
      if (has(s)) { el.value = s; return s; }
      const fb = pickDefaultVoice(exclude || "");
      if (fb && has(fb)) el.value = fb;
      else if (el.options.length) el.selectedIndex = 0;
      return el.value;
    };
    set("ab-scenario", opts.scenario || "audiobook");
    set("ab-input-mode", opts.input_mode || "paste");
    if (opts.text !== undefined && opts.text !== null) set("ab-text", opts.text);
    setVoice("ab-narrator-voice", opts.narrator_voice, "");
    // 向导快照显式给了旁白音色就按“用户已选”处理；narrator_auto=true 时才交给后端自动选
    st.narratorTouched = !!(opts.narrator_voice && opts.narrator_auto !== true);
    setChk("ab-multi-voice", opts.multi_voice);
    set("ab-emotion-mode", opts.emotion_mode || "auto");
    set("ab-unified-emotion", opts.unified_emotion || "contemplation");
    set("ab-expressiveness", opts.expressiveness || "auto");
    set("ab-granularity", opts.granularity || "run");
    const hostA = setVoice("ab-host-a-voice", opts.host_a_voice, "");
    setVoice("ab-host-b-voice", opts.host_b_voice, hostA);
    set("ab-target-minutes", opts.target_minutes || 0);
    syncControls();
    scheduleEstimate();
  }

  function renderEmotionChips() {
    const box = $("ab-emotion-chips");
    if (!box) return;
    box.innerHTML = st.emotions.map((e) =>
      `<button type="button" class="ab-emo-option" data-emotion="${esc(e.id)}" aria-pressed="false">${esc(e.label || e.id)}</button>`
    ).join("");
  }

  function syncCharCount() {
    const mode = $("ab-input-mode") ? $("ab-input-mode").value : "paste";
    const pasteChars = ($("ab-text") ? ($("ab-text").value || "") : "").trim().length;
    const chars = mode === "upload" ? (st.uploadChars || 0) : pasteChars;
    const cc = $("ab-char-count");
    if (cc) cc.textContent = chars + " 字";
    const fn = $("ab-file-name");
    const fi = $("ab-file");
    const f = fi && fi.files && fi.files[0];
    if (fn) fn.textContent = (mode === "upload" && f) ? ("已选择：" + f.name) : "";
  }

  function syncControls() {
    const scenario = $("ab-scenario") ? $("ab-scenario").value : "audiobook";
    document.querySelectorAll("#ab-scenario-cards [data-scenario]").forEach((b) => {
      const on = b.getAttribute("data-scenario") === scenario;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    document.querySelectorAll("#page-audiobook [data-scope]").forEach((el) => {
      el.classList.toggle("hidden", el.getAttribute("data-scope") !== scenario);
    });
    const mode = $("ab-input-mode") ? $("ab-input-mode").value : "paste";
    document.querySelectorAll("#ab-mode-tabs [data-mode]").forEach((b) => {
      const on = b.getAttribute("data-mode") === mode;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll("#page-audiobook [data-pane]").forEach((el) => {
      el.classList.toggle("hidden", el.getAttribute("data-pane") !== mode);
    });
    const emode = $("ab-emotion-mode") ? $("ab-emotion-mode").value : "auto";
    document.querySelectorAll("#ab-emotion-seg [data-emotion-mode]").forEach((b) => {
      const on = b.getAttribute("data-emotion-mode") === emode;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    const unifyWrap = $("ab-unified-emotion-wrap");
    if (unifyWrap) unifyWrap.classList.toggle("hidden", emode === "auto");
    const emo = $("ab-unified-emotion") ? $("ab-unified-emotion").value : "";
    document.querySelectorAll("#ab-emotion-chips [data-emotion]").forEach((b) => {
      const on = b.getAttribute("data-emotion") === emo;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    syncCharCount();
    syncPreviewButtons();
  }

  let _estTimer = null;
  function scheduleEstimate() {
    if (_estTimer) clearTimeout(_estTimer);
    _estTimer = setTimeout(updateEstimate, 400);
  }
  async function readUploadChars() {
    const fi = $("ab-file");
    const f = fi && fi.files && fi.files[0];
    if (!f) { st.uploadChars = 0; return; }
    try {
      const buf = await f.arrayBuffer();
      let text = new TextDecoder("utf-8").decode(buf);
      if (text.indexOf("\uFFFD") >= 0) {
        try { text = new TextDecoder("gb18030").decode(buf); } catch (_) {}
      }
      st.uploadChars = (text || "").trim().length;
    } catch (_) { st.uploadChars = 0; }
  }
  async function updateEstimate() {
    const el = $("ab-estimate");
    if (!el) return;
    const mode = $("ab-input-mode") ? $("ab-input-mode").value : "paste";
    const chars = mode === "upload"
      ? (st.uploadChars || 0)
      : ($("ab-text").value || "").trim().length;
    if (!chars) { el.textContent = "预估：—"; return; }
    try {
      const q = new URLSearchParams({
        chars: String(chars),
        scenario: $("ab-scenario").value,
        granularity: $("ab-granularity").value,
        run_max_chars: $("ab-run-max-chars").value,
        multi_voice: $("ab-multi-voice").checked ? "true" : "false",
      });
      const r = await api("/estimate?" + q.toString());
      const mins = (r.synth_seconds_estimate / 60).toFixed(1);
      const audioMin = (r.audio_seconds / 60).toFixed(1);
      const mp3Mb = (r.mp3_bytes / 1048576).toFixed(1);
      el.textContent = `预估：音频约 ${audioMin} 分钟 · 生成约 ${mins} 分钟 · MP3 约 ${mp3Mb} MB`;
    } catch (_) { el.textContent = "预估：—"; }
  }

  function clearPlayer() {
    const p = $("ab-player");
    if (p) {
      try { p.pause(); } catch (_) {}
      p.removeAttribute("src");
      try { p.load(); } catch (_) {}
    }
    const cap = $("ab-player-caption");
    if (cap) cap.textContent = "";
    const wrap = document.querySelector("#ab-files-card .ab-player-wrap");
    if (wrap) wrap.classList.add("hidden");
    st.playerUrl = "";
    clearSyncPanel();
  }
  function clearFilesUI() {
    const fcard = $("ab-files-card"); if (fcard) fcard.classList.add("hidden");
    const list = $("ab-files-list"); if (list) list.innerHTML = "";
    const sum = $("ab-report-summary"); if (sum) sum.innerHTML = "";
    const empty = $("ab-files-empty"); if (empty) empty.classList.add("hidden");
    clearPlayer();
    st.files = [];
    st.filesLoaded = false;
    updateDebug();
  }
  function clearScriptUI() {
    const card = $("ab-script-card"); if (card) card.classList.add("hidden");
    const mkNotice = $("ab-marker-notice");
    if (mkNotice) { mkNotice.textContent = ""; mkNotice.classList.add("hidden"); }
    const stats = $("ab-script-stats"); if (stats) stats.innerHTML = "";
    const sum = $("ab-script-summary"); if (sum) sum.textContent = "";
    const edist = $("ab-emotion-dist"); if (edist) edist.innerHTML = "";
    const sbox = $("ab-sentences-body"); if (sbox) sbox.innerHTML = "";
    const table = $("ab-voices-table");
    if (table) {
      const tb = table.querySelector("tbody");
      if (tb) tb.innerHTML = "";
    }
    st.script = null;
    st.lastLoadedScriptKey = "";
    updateDebug();
  }
  function updateDebug() {
    const el = $("data-audiobook");
    if (!el) return;
    let text = "（暂无数据）";
    try {
      const sc = st.script;
      const scriptSum = sc ? {
        mode: sc.mode,
        degraded: !!sc.degraded,
        degrade_reason: sc.degrade_reason || "",
        chapters: (sc.chapters || []).length,
        sentences: (sc.chapters || []).reduce((n, ch) => n + ((ch.sentences || []).length), 0),
        voices: sc.voices || {},
        target: sc.target || {},
      } : null;
      const obj = {
        job: st.job ? {
          id: st.job.id, scenario: st.job.scenario, status: st.job.status,
          chars: st.job.chars, chapters: (st.job.chapters || []).length,
          progress: st.job.progress || {}, error: st.job.error || "",
          degraded: !!st.job.degraded, degrade_reason: st.job.degrade_reason || "",
        } : null,
        script: scriptSum,
        files: (st.files || []).map((x) => ({
          name: x.name, kind: x.kind, bytes: x.bytes, duration_sec: x.duration_sec, url: x.url,
        })),
      };
      text = JSON.stringify(obj, null, 2);
    } catch (_) { text = "（无法序列化调试信息）"; }
    if (text.length > 50000) text = text.slice(0, 50000) + "\n…（超过 50KB，已截断）";
    el.textContent = text;
  }
  function resetResultCards() {
    clearScriptUI();
    clearFilesUI();
  }

  async function createJob() {
    setError("");
    const f = readForm();
    try {
      setHint("创建任务…");
      let upload_id = "";
      if (f.input_mode === "upload") {
        const fi = $("ab-file");
        if (!fi.files || !fi.files.length) throw new Error("请选择 .txt / .md 文件");
        const fd = new FormData();
        fd.append("file", fi.files[0]);
        const res = await fetch(API + "/jobs/upload", { method: "POST", body: fd });
        const jb = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(jb.detail || ("上传失败 HTTP " + res.status));
        upload_id = jb.upload_id;
        setHint(`已上传（${jb.chars} 字），正在创建任务…`);
      }
      if (f.input_mode === "upload") f.text = "";
      if (!f.text.trim() && !upload_id) throw new Error("请输入正文或上传文件");
      const body = Object.assign({ owner: OWNER, upload_id: upload_id }, f);
      delete body.input_mode;
      const r = await api("/jobs", { method: "POST", body: JSON.stringify(body) });
      st.jobId = r.job.id;
      resetResultCards();
      st.job = r.job;
      renderJob();
      await api("/jobs/" + st.jobId + "/script", { method: "POST", body: "{}" });
      setHint("任务已创建，正在分析脚本…");
      await loadScript();
      startPolling();
      return st.jobId;
    } catch (e) {
      setError(e.message);
      setHint("创建失败", true);
      throw e;
    }
  }

  function startPolling() {
    stopPolling();
    st.pollTimer = setInterval(pollOnce, 1500);
    pollOnce();
  }
  function stopPolling() {
    if (st.pollTimer) { clearInterval(st.pollTimer); st.pollTimer = null; }
  }

  async function pollOnce() {
    if (!st.jobId) return;
    const jobId = st.jobId;
    try {
      const r = await api("/jobs/" + jobId);
      if (st.jobId !== jobId) return;
      st.job = r.job;
      renderJob();
      const status = st.job.status;
      const key = status + ":" + (st.job.updated || 0);
      if (["script_ready", "synthesizing", "merging", "done", "stopped", "failed"].includes(status) &&
          st.lastLoadedScriptKey !== key) {
        st.lastLoadedScriptKey = key;
        await loadScript();
      }
      if (status === "script_ready" && st.autoSynth) {
        st.autoSynth = false;
        await startSynth();
        return;
      }
      if (status === "failed" && st.autoSynth) {
        st.autoSynth = false;
        setHint("脚本分析失败，未自动开始合成", true);
      }
      if (status === "script_ready") {
        setHint("脚本已就绪，可点击「开始合成」");
      } else if (status === "analyzing") {
        const ap = Number((st.job.progress || {}).analyze_pct || 0);
        setHint("正在分析脚本 " + ap + "%…");
      } else if (status === "stopped") {
        setHint("已停止");
      }
      if (status === "done" && !st.filesLoaded) {
        await loadFiles();
        setHint("合成完成");
      }
      if (!["analyzing", "synthesizing", "merging"].includes(status)) stopPolling();
    } catch (e) {
      setError(e.message);
      stopPolling();
    }
  }

  function renderJob() {
    const job = st.job;
    const pageEl = $("page-audiobook");
    const badge = $("ab-job-status");
    const meta = $("ab-job-meta");
    const bar = $("ab-progress-bar");
    const pctEl = $("ab-progress-pct");
    const ptext = $("ab-progress-text");
    const deg = $("ab-degrade-banner");
    const emptyEl = $("ab-empty-state");
    if (!job) {
      if (pageEl) pageEl.setAttribute("data-job-state", "idle");
      if (badge) { badge.textContent = "空闲"; badge.setAttribute("data-state", "idle"); }
      if (meta) meta.textContent = "";
      if (bar) bar.style.width = "0%";
      if (pctEl) pctEl.textContent = "0%";
      if (ptext) ptext.textContent = "尚未创建任务";
      if (deg) deg.classList.add("hidden");
      if (emptyEl) emptyEl.classList.remove("hidden");
      const createBtn = $("ab-create-btn"); if (createBtn) createBtn.disabled = false;
      const synthBtn = $("ab-synth-btn"); if (synthBtn) synthBtn.disabled = true;
      const stopBtn = $("ab-stop-btn"); if (stopBtn) stopBtn.disabled = true;
      const clearBtn = $("ab-clear-btn"); if (clearBtn) clearBtn.disabled = true;
      const mergeBtn = $("ab-merge-btn"); if (mergeBtn) mergeBtn.disabled = true;
      updateDebug();
      return;
    }
    const status = job.status || "created";
    if (pageEl) pageEl.setAttribute("data-job-state", status);
    if (emptyEl) emptyEl.classList.add("hidden");
    if (badge) {
      badge.textContent = STATUS_TEXT[status] || status;
      badge.setAttribute("data-state", status);
    }
    const prog = job.progress || {};
    const total = Number(prog.total_runs || 0);
    const done = Number(prog.done_runs || 0);
    const analyzePct = Number(prog.analyze_pct || 0);
    let pct;
    if (status === "done") pct = 100;
    else if (status === "script_ready") pct = 100;
    else if (status === "analyzing") pct = Math.max(0, Math.min(99, Math.round(analyzePct)));
    else if (total > 0) pct = Math.round(done * 100 / total);
    else if (status === "merging") pct = 98;
    else if (prog.analyze_pct != null) pct = Math.max(0, Math.min(99, Math.round(analyzePct)));
    else pct = 0;
    if (bar) bar.style.width = pct + "%";
    if (pctEl) pctEl.textContent = pct + "%";
    if (meta) {
      const parts = [];
      if (job.chars) parts.push(job.chars + " 字");
      if (job.chapters && job.chapters.length) parts.push(job.chapters.length + " 章");
      if (total) parts.push(`run ${done}/${total}`);
      if (job.elapsed_sec) parts.push("已用 " + Math.round(job.elapsed_sec) + " s");
      if (job.eta_sec) parts.push("预计剩余 " + Math.round(job.eta_sec) + " s");
      meta.textContent = parts.join(" · ");
    }
    if (ptext) {
      let t = prog.current || "";
      if (job.error) t = (t ? t + " · " : "") + job.error;
      if (!t) {
        if (status === "done") t = "全部片段已合成并合并完成";
        else if (status === "script_ready") t = "脚本已就绪，可点击「开始合成」";
        else if (status === "analyzing") t = "正在分析脚本…";
        else if (status === "stopped") t = "任务已停止";
        else if (status === "failed") t = "任务失败";
        else t = st.jobId ? ("任务 " + st.jobId) : "尚未创建任务";
      }
      ptext.textContent = t;
    }
    if (deg) {
      const reason = job.degrade_reason || (st.script && st.script.degrade_reason) || "";
      if (job.degraded || reason) {
        deg.textContent = "已降级（仍带情绪）：" + (reason || "LLM 不可用，已使用统一情绪 / 单音色");
        deg.classList.remove("hidden");
      } else {
        deg.classList.add("hidden");
      }
    }
    const running = ["analyzing", "synthesizing", "merging"].includes(status);
    const createBtn = $("ab-create-btn"); if (createBtn) createBtn.disabled = running;
    const synthBtn = $("ab-synth-btn"); if (synthBtn) synthBtn.disabled = running || !["script_ready", "stopped", "failed", "done"].includes(status);
    const stopBtn = $("ab-stop-btn"); if (stopBtn) stopBtn.disabled = !running;
    const clearBtn = $("ab-clear-btn"); if (clearBtn) clearBtn.disabled = !st.jobId;
    const mergeBtn = $("ab-merge-btn"); if (mergeBtn) mergeBtn.disabled = running || status !== "done";
    updateDebug();
  }

  async function loadScript() {
    if (!st.jobId) return;
    const jobId = st.jobId;
    try {
      const r = await api("/jobs/" + jobId + "/script");
      if (st.jobId !== jobId) return;
      st.script = r.script;
      renderScript();
    } catch (_) {}
  }

  function renderScript() {
    const card = $("ab-script-card");
    const script = st.script;
    if (!card || !script) return;
    card.classList.remove("hidden");
    const chapters = script.chapters || [];
    const sents = [];
    chapters.forEach((ch) => (ch.sentences || []).forEach((s) => sents.push(s)));
    const emoDist = {};
    sents.forEach((s) => { const e = s.emotion || "contemplation"; emoDist[e] = (emoDist[e] || 0) + 1; });
    const tg = script.target || {};
    let tgText = "";
    if (tg.minutes > 0) {
      tgText = `目标 ${tg.minutes} 分钟 / 实际约 ${tg.actual_minutes} 分钟（偏差 ${tg.deviation_pct}%）`;
    } else if (tg.actual_minutes) {
      tgText = `实际约 ${tg.actual_minutes} 分钟`;
    }
    const modeText = script.mode ? String(script.mode) : "-";
    const mkNotice = $("ab-marker-notice");
    if (mkNotice) {
      const msg = script.notice || "";
      mkNotice.textContent = msg;
      mkNotice.classList.toggle("hidden", !msg);
    }
    const mkFound = (script.markers || []).filter((m) => m && m.found);
    const mkText = mkFound.length
      ? " · 标识：" + mkFound.map((m) => `${esc(m.host)} / ${esc(m.guest)}`).join("；")
      : "";
    const stats = $("ab-script-stats");
    if (stats) {
      const chips = [];
      chips.push(`<span class="ab-stat-chip"><span class="ab-stat-num">${chapters.length}</span> 章</span>`);
      chips.push(`<span class="ab-stat-chip"><span class="ab-stat-num">${sents.length}</span> 句</span>`);
      chips.push(`<span class="ab-stat-chip is-accent">模式 <span class="ab-stat-num">${esc(modeText)}</span></span>`);
      if (tg.minutes > 0) {
        chips.push(`<span class="ab-stat-chip is-warm">目标 <span class="ab-stat-num">${esc(tg.minutes)}</span> 分钟</span>`);
        chips.push(`<span class="ab-stat-chip is-warm">偏差 <span class="ab-stat-num">${esc(tg.deviation_pct)}%</span></span>`);
      } else if (tg.actual_minutes) {
        chips.push(`<span class="ab-stat-chip is-warm">约 <span class="ab-stat-num">${esc(tg.actual_minutes)}</span> 分钟</span>`);
      }
      if (emosScriptDegraded()) chips.push('<span class="ab-stat-chip is-danger">已降级</span>');
      stats.innerHTML = chips.join("");
    }
    const sum = $("ab-script-summary");
    if (sum) {
      const emoText = Object.keys(emoDist).map((k) => `${labelOfEmotion(k)}×${emoDist[k]}`).join("，");
      sum.textContent = `共 ${chapters.length} 章 / ${sents.length} 句 · 模式 ${modeText}` +
        (emosScriptDegraded() ? " · 已降级" : "") + (tgText ? " · " + tgText : "") + mkText +
        (emoText ? " · 情绪分布：" + emoText : "");
    }
    const edist = $("ab-emotion-dist");
    if (edist) {
      const keys = Object.keys(emoDist).sort((a, b) => emoDist[b] - emoDist[a]);
      edist.innerHTML = keys.map((k) =>
        `<span class="ab-emo-chip">${esc(labelOfEmotion(k))}<span class="ab-emo-num">×${emoDist[k]}</span></span>`
      ).join("");
    }
    const table = $("ab-voices-table");
    if (table) {
      const voices = script.voices || {};
      const isPodcast = !!(st.job && st.job.scenario === "podcast");
      const spkLabel = (spk) => {
        if (spk === "narrator") return "旁白";
        if (isPodcast && (spk === "A" || spk === "B")) return "主持 " + spk;
        return spk;
      };
      const rows = Object.keys(voices).map((spk) => {
        const cfg = voices[spk] || {};
        const known = st.voices.some((v) => v.id === cfg.voice);
        const vOpts = (!known && cfg.voice)
          ? `<option value="${esc(cfg.voice)}" disabled selected>已删除音色 ${esc(cfg.voice)}</option>` + groupedOptionsHtml(voiceOptions(), "")
          : groupedOptionsHtml(voiceOptions(), cfg.voice);
        const eOpts = emotionOptions().map((e) =>
          `<option value="${esc(e.id)}"${e.id === cfg.emotion ? " selected" : ""}>${esc(e.label)}</option>`).join("");
        return `<tr data-speaker="${esc(spk)}">
          <td>${esc(spkLabel(spk))}</td>
          <td><select data-role="voice" aria-label="音色">${vOpts}</select></td>
          <td><select data-role="emotion" aria-label="默认情绪">${eOpts}</select></td>
          <td class="ab-preview-cell"><button type="button" class="ab-btn ab-btn-mini ab-preview-btn" title="试听当前音色" aria-label="试听当前音色">${previewIcon(false)}</button></td>
        </tr>`;
      });
      table.innerHTML =
        `<thead><tr><th>角色</th><th>音色</th><th>默认情绪</th><th>试听</th></tr></thead><tbody>${rows.join("") || "<tr><td colspan=4>无</td></tr>"}</tbody>`;
      syncPreviewButtons();
    }
    renderSentences();
    updateDebug();
  }
  function emosScriptDegraded() {
    return !!(st.script && (st.script.degraded || st.script.degrade_reason));
  }
  function labelOfEmotion(id) {
    const e = st.emotions.find((x) => x.id === id);
    return e ? e.label : id;
  }
  function speakerLabel(spk) {
    const isPodcast = !!(st.job && st.job.scenario === "podcast");
    if (spk === "narrator") return "旁白";
    if (isPodcast && (spk === "A" || spk === "B")) return "主持 " + spk;
    return spk || "旁白";
  }
  function voiceLabel(vid) {
    const v = st.voices.find((x) => x.id === vid);
    return v ? (v.label || vid) : (vid || "—");
  }
  // 下拉选「自动」时括号里显示当前任务档位/分句弱强判定的实际结论。
  function expressiveOptions(s) {
    const autoExp = s && s.effective ? s.effective.auto_expressive : undefined;
    let autoLabel = "强弱：自动";
    if (autoExp === "expressive_high") autoLabel = "强弱：自动（强）";
    else if (autoExp === "expressive_low") autoLabel = "强弱：自动（弱）";
    else if (autoExp === "") autoLabel = "强弱：自动（不加）";
    return [
      ["", autoLabel],
      ["expressive_high", "强弱：强"],
      ["expressive_low", "强弱：弱"],
      ["none", "强弱：不加"],
    ];
  }
  function sentMetaHtml(s) {
    const emo = s.emotion || "contemplation";
    const exp = s.expressive || "";
    return `<span class="ab-sent-meta">` +
      `<span class="ab-sent-spk">${esc(speakerLabel(s.speaker || "narrator"))}</span>` +
      `<span class="ab-sent-voice">${esc(voiceLabel(s.voice || ""))}</span>` +
      `<select class="ab-sent-emo" data-role="emotion" aria-label="情绪">` +
      emotionOptions().map((e) => `<option value="${esc(e.id)}"${e.id === emo ? " selected" : ""}>${esc(e.label)}</option>`).join("") +
      `</select>` +
      `<select class="ab-sent-emo ab-sent-exp" data-role="expressive" aria-label="情绪强弱">` +
      expressiveOptions(s).map((it) => `<option value="${it[0]}"${it[0] === exp ? " selected" : ""}>${it[1]}</option>`).join("") +
      `</select></span>`;
  }
  function renderSentences() {
    const box = $("ab-sentences-body");
    if (!box) return;
    const script = st.script;
    if (!script) { box.innerHTML = ""; return; }
    const chapters = script.chapters || [];
    // 有成品时间轴时，同一份分句列表直接承载播放同步高亮与点击跳转
    const tlKeys = new Set();
    if (st.timeline) {
      (st.timeline.chapters || []).forEach((ch) => {
        const sents = ch.sentences || [];
        sents.forEach((s, pos) => {
          const idx = (s.i != null) ? s.i : pos;
          tlKeys.add(ch.idx + ":" + idx);
        });
      });
    }
    const running = !!(st.job && ["analyzing", "synthesizing", "merging"].includes(st.job.status));
    const html = chapters.map((ch) => {
      const sents = ch.sentences || [];
      const rows = sents.map((s, pos) => {
        const idx = (s.i != null) ? s.i : pos;
        const key = ch.idx + ":" + idx;
        const sync = tlKeys.has(key);
        const syncAttr = sync ? ` data-sent-key="${esc(key)}"` : "";
        return `<li class="ab-sentence-row${sync ? " ab-sync-row" : ""}" data-ch="${esc(ch.idx)}" data-i="${esc(idx)}"${syncAttr}>` +
          sentMetaHtml(s) +
          `<span class="ab-sent-text">${esc(s.text || "")}</span></li>`;
      }).join("");
      const list = `<ul class="ab-sent-list">${rows}</ul>`;
      const inner = sents.length > 500
        ? `<details class="ab-sent-ch-group"><summary>第 ${esc(ch.idx)} 章 · ${sents.length} 句（点击展开）</summary>${list}</details>`
        : list;
      return `<section class="ab-sent-ch" data-ch="${esc(ch.idx)}">` +
        `<div class="ab-sent-ch-title">${esc(ch.title || ("第" + ch.idx + "章"))} · ${sents.length} 句</div>` +
        inner + `</section>`;
    }).join("");
    box.innerHTML = html || `<div class="ab-hint">暂无分句</div>`;
    if (running) {
      box.querySelectorAll("select[data-role]").forEach((el) => { el.disabled = true; });
    }
    if (st.timeline && st.playerUrl) syncHighlight(true);
  }
  // 逐句情绪 / 强弱共用同一套保存流程（role: "emotion" | "expressive"）
  async function saveSentenceField(ch, idx, sel, role) {
    if (!st.jobId || !st.script) return;
    const jobId = st.jobId;
    const isExp = role === "expressive";
    const label = isExp ? "强弱" : "情绪";
    const chObj = (st.script.chapters || []).find((c) => Number(c.idx) === Number(ch));
    const sents = (chObj && chObj.sentences) || [];
    const sent = sents.find((s, i) => Number(s.i != null ? s.i : i) === Number(idx));
    const prev = sent ? ((isExp ? sent.expressive : sent.emotion) || "") : "";
    const next = sel.value;
    if (!sent || next === prev) return;
    sel.disabled = true;
    setError("");
    try {
      setHint("保存" + label + "修改…");
      const r = await api("/jobs/" + jobId + "/sentences/" + role, {
        method: "POST",
        body: JSON.stringify({ chapter: Number(ch), index: Number(idx), [role]: next, owner: OWNER }),
      });
      if (st.jobId !== jobId) return;
      if (r && r.changed === false) { sel.disabled = false; return; }
      await loadScript();
      if (st.jobId !== jobId) return;
      if (r && r.audio_cleared) {
        clearFilesUI();
        clearPlayer();
        st.filesLoaded = false;
      }
      const jr = await api("/jobs/" + jobId);
      if (st.jobId !== jobId) return;
      st.job = jr.job;
      renderJob();
      setHint("已修改第 " + Number(ch) + " 章第 " + (Number(idx) + 1) + " 句" + (isExp ? "情绪强弱" : "情绪") + "；重新合成时只合成受影响片段", false);
    } catch (e) {
      sel.value = prev;
      try { sel.disabled = false; } catch (_) {}
      setError(e.message);
      setHint(label + "保存失败，已恢复原值", true);
    }
  }
  function clearSyncPanel() {
    st.timeline = null;
    st.syncCtx = null;
    st.activeSentKey = "";
    syncLoopStop();
    renderSentences();
  }
  function buildSyncCtx() {
    const tl = st.timeline;
    if (!tl) return null;
    const url = String(st.playerUrl || "");
    const name = (url.split("/").pop() || "").split("?")[0];
    const chapters = tl.chapters || [];
    const items = [];
    const mergedFile = (tl.merged && tl.merged.file) || "merged.mp3";
    if (name === mergedFile) {
      chapters.forEach((ch) => {
        (ch.sentences || []).forEach((s, pos) => {
          if (s.missing || s.merged_start_sec == null || s.merged_end_sec == null) return;
          const idx = (s.i != null) ? s.i : pos;
          items.push({ key: ch.idx + ":" + idx, start: Number(s.merged_start_sec), end: Number(s.merged_end_sec) });
        });
      });
    } else {
      const m = /^ch(\d+)\.mp3$/.exec(name);
      const chIdx = m ? parseInt(m[1], 10) : NaN;
      const ch = chapters.find((c) => Number(c.idx) === chIdx);
      if (!ch) return null;
      (ch.sentences || []).forEach((s, pos) => {
        if (s.missing) return;
        const idx = (s.i != null) ? s.i : pos;
        items.push({ key: ch.idx + ":" + idx, start: Number(s.start_sec), end: Number(s.end_sec) });
      });
    }
    items.sort((a, b) => a.start - b.start);
    const map = {};
    items.forEach((it, i) => { map[it.key] = i; });
    return { items, map };
  }
  function scrollRowIntoView(box, el) {
    if (!box || !el) return;
    const det = el.closest ? el.closest("details") : null;
    if (det && !det.open) det.open = true;
    const r = el.getBoundingClientRect();
    const br = box.getBoundingClientRect();
    if (!r.height && !r.width) return;
    const margin = 8;
    if (r.top < br.top + margin) box.scrollTop -= (br.top + margin - r.top);
    else if (r.bottom > br.bottom - margin) box.scrollTop += (r.bottom - br.bottom + margin);
  }
  function syncHighlight(force) {
    const player = $("ab-player");
    const box = $("ab-sentences-body");
    if (!player || !box || !st.timeline) return;
    const ctx = st.syncCtx || (st.syncCtx = buildSyncCtx());
    if (!ctx || !ctx.items.length) {
      if (force) {
        box.querySelectorAll(".ab-sentence-row.is-active, .ab-sentence-row.is-past").forEach((el) => {
          el.classList.remove("is-active"); el.classList.remove("is-past");
        });
        st.activeSentKey = "";
      }
      return;
    }
    const t = Number(player.currentTime || 0);
    const playing = !player.paused;
    let lo = 0, hi = ctx.items.length - 1, activeIdx = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (ctx.items[mid].start <= t + 0.02) { activeIdx = mid; lo = mid + 1; } else hi = mid - 1;
    }
    if (!playing && t < 0.05) activeIdx = -1;
    const active = activeIdx >= 0 ? ctx.items[activeIdx] : null;
    const key = active ? active.key : "";
    if (!force && key === st.activeSentKey) return;
    st.activeSentKey = key;
    let target = null;
    box.querySelectorAll(".ab-sync-row").forEach((el) => {
      const k = el.getAttribute("data-sent-key");
      const ii = ctx.map[k];
      const isActive = !!active && ii === activeIdx;
      el.classList.toggle("is-active", isActive);
      el.classList.toggle("is-past", ii != null && activeIdx >= 0 && ii < activeIdx);
      if (isActive) target = el;
    });
    if (target) scrollRowIntoView(box, target);
  }
  // 播放时用 rAF 逐帧跟随 currentTime（timeupdate 只有 ~4Hz，高亮会跳变）
  let syncLoopRaf = 0;
  function syncLoopStop() {
    if (syncLoopRaf) { cancelAnimationFrame(syncLoopRaf); syncLoopRaf = 0; }
  }
  function syncLoopTick() {
    syncLoopRaf = 0;
    const p = $("ab-player");
    if (!p || p.paused || p.ended) { syncHighlight(false); return; }
    syncHighlight(false);
    syncLoopRaf = requestAnimationFrame(syncLoopTick);
  }
  function syncLoopStart() {
    if (!syncLoopRaf) syncLoopRaf = requestAnimationFrame(syncLoopTick);
  }

  async function saveVoices() {
    if (!st.jobId || !st.script) return;
    const jobId = st.jobId;
    const table = $("ab-voices-table");
    const out = {};
    if (table) {
      const curVoices = (st.script && st.script.voices) || {};
      table.querySelectorAll("tr[data-speaker]").forEach((tr) => {
        const spk = tr.getAttribute("data-speaker");
        const vs = tr.querySelector('select[data-role="voice"]');
        const es = tr.querySelector('select[data-role="emotion"]');
        const item = {};
        const cur = curVoices[spk] || {};
        // 只提交改动过的 voice / emotion（历史任务里的已删除音色不会被静默改写）。
        if (vs && vs.value && vs.value !== (cur.voice || "")) item.voice = vs.value;
        // 只在用户改了默认情绪时才提交 emotion（否则后端会抹平逐句情绪）。
        if (es && es.value !== (cur.emotion || "")) item.emotion = es.value;
        if (Object.keys(item).length) out[spk] = item;
      });
    }
    if (!Object.keys(out).length) { setHint("没有改动"); return; }
    try {
      setHint("保存角色映射…");
      await api("/jobs/" + jobId + "/voices", { method: "POST", body: JSON.stringify({ voices: out, owner: OWNER }) });
      if (st.jobId !== jobId) return;
      await loadScript();
      if (st.jobId !== jobId) return;
      clearFilesUI();
      const r = await api("/jobs/" + jobId);
      if (st.jobId !== jobId) return;
      st.job = r.job;
      renderJob();
      setHint("角色映射已保存", false);
    } catch (e) {
      setError(e.message);
    }
  }

  function downloadJsonFile(filename, data) {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "audiobook-script.json";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      try { a.remove(); } catch (_) {}
      try { URL.revokeObjectURL(url); } catch (_) {}
    }, 1500);
  }

  async function exportScript() {
    if (!st.jobId || !st.script) return;
    const jobId = st.jobId;
    setError("");
    try {
      setHint("导出分析结果…");
      const r = await api("/jobs/" + jobId + "/script/export");
      if (st.jobId !== jobId) return;
      if (!r || !r.export) throw new Error("导出内容为空");
      const name = r.filename || ("audiobook-script-" + jobId + ".json");
      downloadJsonFile(name, r.export);
      setHint("分析结果已导出：" + name, false);
    } catch (e) {
      setHint("导出失败", true);
      setError(e.message);
    }
  }

  async function importScriptFile(ev) {
    const inp = ev && ev.target;
    const file = inp && inp.files && inp.files[0];
    if (!file) return;
    const jobId = st.jobId;
    setError("");
    try {
      if (!jobId || !st.script) throw new Error("请先创建任务并分析脚本，再导入分析结果");
      setHint("读取导入文件…");
      let data = null;
      try { data = JSON.parse(await file.text()); } catch (_) { throw new Error("文件不是合法的 JSON"); }
      setHint("导入分析结果…");
      const r = await api("/jobs/" + jobId + "/script/import", {
        method: "POST",
        body: JSON.stringify({ export: data, owner: OWNER }),
      });
      if (st.jobId !== jobId) return;
      await loadScript();
      if (st.jobId !== jobId) return;
      clearFilesUI();
      const jr = await api("/jobs/" + jobId);
      if (st.jobId !== jobId) return;
      st.job = jr.job;
      renderJob();
      const ap = (r && r.applied) || {};
      setHint("分析结果已导入（" + (ap.sentences || 0) + " 句 / " + (ap.speakers || 0) + " 个角色）", false);
    } catch (e) {
      setHint("导入失败", true);
      setError(e.message);
    } finally {
      try { if (inp) inp.value = ""; } catch (_) {}
    }
  }

  async function startSynth() {
    if (!st.jobId) return;
    setError("");
    try {
      setHint("开始合成…");
      st.filesLoaded = false;
      await api("/jobs/" + st.jobId + "/synthesize", { method: "POST", body: JSON.stringify({ owner: OWNER }) });
      startPolling();
    } catch (e) { setError(e.message); setHint("启动合成失败", true); }
  }

  async function stopJob() {
    if (!st.jobId) return;
    const jobId = st.jobId;
    st.autoSynth = false;
    try {
      setHint("停止中…");
      await api("/jobs/" + jobId + "/stop", { method: "POST", body: JSON.stringify({ owner: OWNER }) });
      const r = await api("/jobs/" + jobId);
      if (st.jobId !== jobId) return;
      st.job = r.job;
      renderJob();
      pollOnce();
    } catch (e) { setError(e.message); }
  }

  async function clearJob() {
    if (!st.jobId) return;
    if (!confirm("确认删除当前任务及其已合成音频？")) return;
    st.autoSynth = false;
    try {
      await api("/jobs/" + st.jobId, { method: "DELETE" });
    } catch (_) {}
    stopPolling();
    st.jobId = null; st.job = null;
    resetResultCards();
    renderJob();
    setHint("已清空任务");
    setError("");
  }

  async function mergeJob() {
    if (!st.jobId) return;
    try {
      setHint("合并整本…");
      await api("/jobs/" + st.jobId + "/merge", { method: "POST", body: "{}" });
      st.filesLoaded = false;
      startPolling();
    } catch (e) { setError(e.message); }
  }

  async function loadFiles() {
    if (!st.jobId) return;
    const jobId = st.jobId;
    try {
      const both = await Promise.all([
        api("/jobs/" + jobId + "/files"),
        api("/jobs/" + jobId + "/timeline").catch(() => null),
      ]);
      if (st.jobId !== jobId) return;
      const r = both[0];
      st.filesLoaded = true;
      st.timeline = (both[1] && both[1].timeline) || null;
      renderFiles(r.files || [], r.report || {});
      renderSentences();
    } catch (_) {}
  }

  function fileMetaText(f) {
    const mb = ((f.bytes || 0) / 1048576).toFixed(2) + " MB";
    const dur = f.duration_sec ? " · " + (f.duration_sec / 60).toFixed(1) + " 分钟" : "";
    return mb + dur;
  }

  function setPlayerSrc(url, label) {
    const p = $("ab-player");
    if (!p) return;
    const wrap = document.querySelector("#ab-files-card .ab-player-wrap");
    if (wrap) wrap.classList.remove("hidden");
    const prev = p.getAttribute("src") || "";
    if (url && prev !== url) {
      p.setAttribute("src", url);
      try { p.load(); } catch (_) {}
    } else if (!url) {
      try { p.pause(); } catch (_) {}
      p.removeAttribute("src");
      try { p.load(); } catch (_) {}
    }
    const cap = $("ab-player-caption");
    if (cap) cap.textContent = label || "";
    document.querySelectorAll("#ab-files-list .ab-file-row").forEach((li) => {
      li.classList.toggle("is-playing", !!url && li.getAttribute("data-url") === url);
    });
    st.playerUrl = url || "";
    st.syncCtx = null;
    st.activeSentKey = "";
    syncLoopStop();
    if (url) syncHighlight(true);
  }

  function renderFiles(files, report) {
    const card = $("ab-files-card");
    const list = $("ab-files-list");
    const sum = $("ab-report-summary");
    const empty = $("ab-files-empty");
    if (!card || !list) return;
    st.files = files || [];
    if (!files.length) {
      card.classList.add("hidden");
      list.innerHTML = "";
      if (sum) sum.innerHTML = "";
      if (empty) empty.classList.add("hidden");
      clearPlayer();
      updateDebug();
      return;
    }
    card.classList.remove("hidden");
    if (sum) {
      const dur = report.total_duration_sec || 0;
      const chapterCount = files.filter((f) => f.kind === "chapter").length;
      const failed = (report.failed_runs || []).length;
      const hasMerged = files.some((f) => f.kind === "merged");
      const chips = [];
      chips.push(`<span class="ab-stat-chip is-accent">总时长 <span class="ab-stat-num">${(dur / 60).toFixed(1)}</span> 分钟</span>`);
      chips.push(`<span class="ab-stat-chip">章节 <span class="ab-stat-num">${chapterCount}</span> 个</span>`);
      if (hasMerged) chips.push('<span class="ab-stat-chip is-warm">已合并整本</span>');
      if (failed) chips.push(`<span class="ab-stat-chip is-danger">失败 run ${failed} 个</span>`);
      sum.innerHTML = chips.join("");
    }
    if (empty) empty.classList.add("hidden");
    list.innerHTML = files.map((f) => {
      const tag = f.kind === "merged" ? "整本合并" : "章节";
      return `<li class="ab-file-row" data-kind="${esc(f.kind || "chapter")}" data-url="${esc(f.url)}">
        <div class="ab-file-main">
          <span class="ab-file-tag">${esc(tag)}</span>
          <span class="ab-file-name">${esc(f.name)}</span>
          <span class="ab-file-meta">${esc(fileMetaText(f))}</span>
        </div>
        <div class="ab-file-actions">
          <button type="button" class="ab-btn ab-btn-mini ab-play-btn" data-url="${esc(f.url)}">播放</button>
          <a class="ab-btn ab-btn-mini ab-dl-btn" href="${esc(f.url)}" download="${esc(f.name)}">下载</a>
        </div>
      </li>`;
    }).join("");
    const merged = files.find((f) => f.kind === "merged");
    const target = merged || files[0];
    const label = (merged ? "整本合并：" : "章节：") + target.name + " · " + fileMetaText(target);
    setPlayerSrc(target.url, label);
    updateDebug();
  }

  function bind() {
    const on = (id, evt, fn) => { const el = $(id); if (el) el.addEventListener(evt, fn); };
    on("ab-create-btn", "click", () => { st.autoSynth = false; createJob().catch(() => {}); });
    on("ab-synth-btn", "click", startSynth);
    on("ab-stop-btn", "click", stopJob);
    on("ab-clear-btn", "click", clearJob);
    on("ab-save-voices-btn", "click", saveVoices);
    on("ab-export-script-btn", "click", exportScript);
    on("ab-import-script-btn", "click", () => {
      const f = $("ab-import-script-file");
      if (f) { f.value = ""; f.click(); }
    });
    on("ab-import-script-file", "change", importScriptFile);
    on("ab-merge-btn", "click", mergeJob);
    on("ab-text", "input", () => { syncCharCount(); scheduleEstimate(); });
    on("ab-scenario", "change", () => { syncControls(); scheduleEstimate(); });
    on("ab-granularity", "change", scheduleEstimate);
    on("ab-run-max-chars", "change", scheduleEstimate);
    on("ab-multi-voice", "change", scheduleEstimate);
    on("ab-input-mode", "change", () => { syncControls(); scheduleEstimate(); });
    on("ab-emotion-mode", "change", syncControls);
    on("ab-unified-emotion", "change", syncControls);
    on("ab-narrator-voice", "change", () => { st.narratorTouched = true; syncPreviewButtons(); });
    on("ab-host-a-voice", "change", syncPreviewButtons);
    on("ab-host-b-voice", "change", syncPreviewButtons);
    on("ab-file", "change", () => { readUploadChars().then(() => { syncControls(); scheduleEstimate(); }); });

    document.querySelectorAll("#ab-scenario-cards [data-scenario]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const el = $("ab-scenario");
        if (!el) return;
        el.value = btn.getAttribute("data-scenario") || "audiobook";
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
    document.querySelectorAll("#ab-mode-tabs [data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const el = $("ab-input-mode");
        if (!el) return;
        el.value = btn.getAttribute("data-mode") || "paste";
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
    document.querySelectorAll("#ab-emotion-seg [data-emotion-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const el = $("ab-emotion-mode");
        if (!el) return;
        el.value = btn.getAttribute("data-emotion-mode") || "auto";
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
    const chipsBox = $("ab-emotion-chips");
    if (chipsBox) {
      chipsBox.addEventListener("click", (e) => {
        const btn = e.target && e.target.closest ? e.target.closest("[data-emotion]") : null;
        if (!btn) return;
        const el = $("ab-unified-emotion");
        if (!el) return;
        el.value = btn.getAttribute("data-emotion") || "";
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
    }
    on("ab-demo-btn", "click", () => {
      const scEl = $("ab-scenario");
      const scenario = scEl && scEl.value === "podcast" ? "podcast" : "audiobook";
      const modeEl = $("ab-input-mode");
      if (modeEl && modeEl.value !== "paste") {
        modeEl.value = "paste";
        modeEl.dispatchEvent(new Event("change", { bubbles: true }));
      }
      const ta = $("ab-text");
      if (ta) {
        ta.value = DEMO_TEXT[scenario];
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        try { ta.focus(); } catch (_) {}
      }
    });
    const drop = $("ab-dropzone");
    const fi = $("ab-file");
    if (drop && fi) {
      drop.addEventListener("click", () => fi.click());
      drop.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fi.click(); }
      });
      ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => {
        e.preventDefault(); e.stopPropagation(); drop.classList.add("is-drag");
      }));
      ["dragleave", "dragend"].forEach((ev) => drop.addEventListener(ev, (e) => {
        e.preventDefault(); e.stopPropagation(); drop.classList.remove("is-drag");
      }));
      drop.addEventListener("drop", (e) => {
        e.preventDefault(); e.stopPropagation(); drop.classList.remove("is-drag");
        const dt = e.dataTransfer;
        if (dt && dt.files && dt.files.length) {
          try { fi.files = dt.files; } catch (_) {}
          fi.dispatchEvent(new Event("change", { bubbles: true }));
        }
      });
    }
    on("ab-files-list", "click", (e) => {
      const btn = e.target && e.target.closest ? e.target.closest(".ab-play-btn") : null;
      if (!btn) return;
      const url = btn.getAttribute("data-url") || "";
      const f = (st.files || []).find((x) => x.url === url);
      if (!f) return;
      const label = (f.kind === "merged" ? "整本合并：" : "章节：") + f.name + " · " + fileMetaText(f);
      const player = $("ab-player");
      const same = player && (player.getAttribute("src") || "") === url;
      if (!same) setPlayerSrc(url, label);
      if (player) {
        try {
          const pr = player.play();
          if (pr && pr.catch) pr.catch(() => {});
        } catch (_) {}
      }
    });
    const sentBox = $("ab-sentences-body");
    if (sentBox) {
      sentBox.addEventListener("change", (e) => {
        const sel = e.target && e.target.closest ? e.target.closest("select[data-role]") : null;
        if (!sel) return;
        const row = sel.closest(".ab-sentence-row");
        if (!row) return;
        const ch = parseInt(row.getAttribute("data-ch"), 10);
        const idx = parseInt(row.getAttribute("data-i"), 10);
        if (!isFinite(ch) || !isFinite(idx)) return;
        const role = sel.getAttribute("data-role") === "expressive" ? "expressive" : "emotion";
        saveSentenceField(ch, idx, sel, role);
      });
      sentBox.addEventListener("click", (e) => {
        const t = e.target;
        if (!t || !t.closest) return;
        if (t.closest("select, button, a, input, label, option")) return;
        const row = t.closest(".ab-sentence-row.ab-sync-row");
        if (!row) return;
        const player = $("ab-player");
        if (!player) return;
        const ctx = st.syncCtx || (st.syncCtx = buildSyncCtx());
        if (!ctx) return;
        let key = row.getAttribute("data-sent-key");
        if (!key) {
          const ch = parseInt(row.getAttribute("data-ch"), 10);
          const idx = parseInt(row.getAttribute("data-i"), 10);
          if (!isFinite(ch) || !isFinite(idx)) return;
          key = ch + ":" + idx;
        }
        const si = ctx.map[key];
        if (si == null || si < 0) return;
        try { player.currentTime = ctx.items[si].start; } catch (_) {}
        syncHighlight(true);
      });
    }
    const mainPlayer = $("ab-player");
    if (mainPlayer) {
      ["timeupdate", "seeked", "loadedmetadata"].forEach((ev) => {
        mainPlayer.addEventListener(ev, () => syncHighlight(false));
      });
      mainPlayer.addEventListener("play", () => { syncHighlight(false); syncLoopStart(); });
      ["pause", "ended"].forEach((ev) => {
        mainPlayer.addEventListener(ev, () => { syncLoopStop(); syncHighlight(false); });
      });
    }
    const pvAudio = $("ab-voice-preview-audio");
    if (pvAudio) {
      ["play", "pause", "ended"].forEach((ev) => pvAudio.addEventListener(ev, syncPreviewButtons));
      pvAudio.addEventListener("error", () => {
        if (st.previewVoice && st.brokenPreview.indexOf(st.previewVoice) < 0) {
          st.brokenPreview.push(st.previewVoice);
        }
        syncPreviewButtons();
      });
    }
    const pageEl = $("page-audiobook");
    if (pageEl) {
      pageEl.addEventListener("click", (e) => {
        const btn = e.target && e.target.closest ? e.target.closest(".ab-preview-btn") : null;
        if (!btn) return;
        e.preventDefault();
        togglePreview(btn);
      });
    }
    const vTable = $("ab-voices-table");
    if (vTable) {
      vTable.addEventListener("change", (e) => {
        const t = e.target;
        if (t && t.getAttribute && t.getAttribute("data-role") === "voice") syncPreviewButtons();
      });
    }
  }

  async function init() {
    bind();
    await fetchMeta();
    syncControls();
    renderJob();
    updateDebug();
    setHint("就绪");
  }

  init();

  /* 向导模式：全局名约定 ImApp_<app.id 去掉 hyphen> */
  window.ImApp_audiobook = window.ImApp_audiobook || {};
  window.ImApp_audiobook.applyWizardSnapshot = async function (opts) {
    opts = opts || {};
    const scenario = opts.scenario === "podcast" ? "podcast" : "audiobook";
    // 向导框架只看是否抛异常（抛错才留在向导）。
    const text = (opts.text == null ? "" : String(opts.text)).trim() || DEMO_TEXT[scenario];
    st.autoSynth = true;
    try {
      writeForm(Object.assign({}, opts, { scenario: scenario, text: text }));
      const jobId = await createJob();
      return { created: true, job_id: jobId };
    } catch (e) {
      st.autoSynth = false;
      throw e;
    }
  };

  window.addEventListener("wizard:step-rendered", function (ev) {
    const d = ev && ev.detail;
    if (!d || d.appId !== "audiobook" || d.stepId !== "form") return;
    const ta = document.querySelector('[data-field-id="ab-text"]');
    if (!ta) return;
    const wrap = ta.closest(".wd-wizard-field") || ta.parentNode;
    if (!wrap || wrap.querySelector(".ab-wizard-hint")) return;
    const hint = document.createElement("div");
    hint.className = "ab-wizard-hint";
    hint.textContent = "留空将自动使用内置演示文本；模型已就绪时约 1–3 分钟出音频。";
    hint.style.cssText = "margin-top:6px;font-size:12px;line-height:1.5;color:#6b7280;";
    wrap.appendChild(hint);
  });
})();
