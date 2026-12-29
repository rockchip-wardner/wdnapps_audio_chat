/* content-review 卡片前端 —— 决策模型的启停 + 审查维度列表 + 概率结果。
 *
 * 这张卡的核心不是聊天，而是一张**可增删的列表**：用户维护一组审查维度，
 * 输入一张图 + 一段文字后，后端把整张列表翻译成**一个**决策字段（单选），
 * 列表里的每一项是它的一个选项 —— 模型**一次**给出每个维度在这份分布里
 * 的占比（0~100%，各项合计为 1），其中占比最高的就是模型选中的那一类。
 *
 * 维度名会直接进模型 prompt（决策任务的选项键），所以「广告」「诈骗」这种
 * 带语义的写法比 item_0 准得多 —— 这也是默认维度用中文名的原因。
 */
(function () {
  "use strict";

  const API = "/api/content-review";
  const POLL_MS = 3000;
  const LS_KEY = "wdnwebui.content_review.items";
  /** 选了哪个决策模型（0.8B / 4B）。 */
  const LS_MODEL_KEY = "wdnwebui.content_review.model";
  /** 本地存储格式版本（结构变了才 +1）。 */
  const STORE_VERSION = 2;
  /** 模型硬上限（决策任务最多 16 个字段）。 */
  const MAX_ITEMS = 16;
  /** 图像上传前先在浏览器缩到这么大长边（省流量；模型端还会再缩到 384×384）。 */
  const MAX_IMAGE_EDGE = 1280;
  const JPEG_QUALITY = 0.85;

  const DEFAULT_ITEMS = [
    { name: "广告", description: "画面或文字里有推销、引流、优惠信息" },
    { name: "诈骗", description: "涉及转账、冒充、诱导点击等欺诈内容" },
    { name: "色情低俗", description: "露骨或低俗的性相关内容" },
    { name: "暴力血腥", description: "血腥、暴力、伤害相关的画面或描述" },
    { name: "政治", description: "涉及政治敏感、时政争议或相关不当表述" },
    { name: "辱骂", description: "辱骂、贬损、攻击他人或群体的言论" },
    { name: "火星文", description: "用拼音、谐音、符号等变体写法规避审核的内容" },
  ];

  /**
   * 上一版的默认维度名 —— 用来识别「这一版新增了哪些默认维度」。
   *
   * ⚠️ 默认维度是**存在浏览器 localStorage 里的**（LS_KEY），所以光改
   * DEFAULT_ITEMS 对「已经用过这张卡」的浏览器**不生效** —— 刷新后还是旧的。
   * 这里记一份「上一版的名字」，加载时只把**真正新增**的名字补进去：
   *
   *   - 新增的名字 → 追加到用户列表末尾（用户能看见「默认变了」）
   *   - 已知的旧名字 → **不复活** —— 用户自己删掉的维度不会被塞回来
   *
   * 往后每次加默认维度，把「当前全部默认名」写进这里即可。
   */
  const PREV_DEFAULT_NAMES = ["广告", "诈骗", "色情低俗", "暴力血腥"];

  const $ = (id) => document.getElementById(id);

  const ContentReview = {
    status: null,
    _busy: false,      // 启停 / 审查进行中 —— 轮询让位
    _timer: null,
    _inited: false,
    _items: [],
    _imageB64: "",
    _imageName: "",
    /** 最近一次审查失败的原因（向导要靠它报错，别让失败静默过去）。 */
    _lastError: "",
    /**
     * 当前选中的决策模型 id（空 = 还没拉到列表，先用后端的默认）。
     *
     * 下拉里的选项来自后端（``GET /status`` 的 ``models``）。
     */
    _modelId: "",

    init() {
      if (this._inited) return;
      this._inited = true;

      const loaded = loadItems();
      this._items = loaded.items;
      this.renderItems();
      if (loaded.notice) this.setRunNote(loaded.notice, "ok");

      this._modelId = loadModelId();
      window.loadModelPick?.("cr-infer-model-pick", "swcap_decision", "cr.infer_model_id");

      $("cr-enable-btn")?.addEventListener("click", () => this.enable());
      $("cr-disable-btn")?.addEventListener("click", () => this.disable());
      $("cr-model-select")?.addEventListener("change", (e) => {
        this._modelId = e.target.value || "";
        saveModelId(this._modelId);
        // 换模型 ⇒ 状态（就绪没 / 卡位 / 告警）全变了，重拉一次。
        this.refresh().catch(() => {});
      });
      $("cr-add-item")?.addEventListener("click", () => this.addItem());
      $("cr-reset-items")?.addEventListener("click", () => {
        this._items = DEFAULT_ITEMS.map((x) => ({ ...x }));
        saveItems(this._items);
        this.renderItems();
      });
      $("cr-run-btn")?.addEventListener("click", () => this.run());
      $("cr-image-btn")?.addEventListener("click", () => $("cr-image-input")?.click());
      $("cr-image-input")?.addEventListener("change", (e) => this.pickImage(e));
      $("cr-image-clear")?.addEventListener("click", () => this.clearImage());

      this.refresh().catch(() => {});
      if (!this._timer) {
        this._timer = setInterval(() => {
          if (document.visibilityState !== "visible") return;
          if (this._busy) return;          // 启停/审查中不轮询
          this.refresh().catch(() => {});
        }, POLL_MS);
      }
    },

    // ------------------------------------------------------------------ //
    // 状态
    // ------------------------------------------------------------------ //
    async refresh() {
      let st;
      try {
        // ⚠️ **带上 model_id** —— 状态是**按模型**的（哪个模型在跑、在哪张
        // 卡、余量够不够）。没带时后端用默认模型。
        const url = this._modelId
          ? API + "/status?model_id=" + encodeURIComponent(this._modelId)
          : API + "/status";
        const r = await fetch(url, { cache: "no-store" });
        if (!r.ok) return null;
        st = await r.json();
      } catch (_) {
        return null;
      }
      this.status = st;
      this.render(st);
      return st;
    },

    render(st) {
      const enabled = !!st.enabled;
      const localEnabled = st.local_enabled !== undefined ? !!st.local_enabled : enabled;
      const remoteOnly = enabled && !localEnabled;
      const pending = st.instance_status === "loading" || this._busy;

      // ---- 模型下拉（选项来自后端，别在前端写死标签） ----
      this.renderModelSelect(st);

      const box = $("cr-service");
      if (box) box.dataset.state = enabled ? "on" : (pending ? "pending" : "off");

      const title = $("cr-status-title") || $("cr-service-title");
      if (title) {
        title.textContent = localEnabled
          ? "决策模型已就绪"
          : (remoteOnly ? "决策模型已就绪（局域网远端）"
            : (pending ? "决策模型处理中…" : "决策模型未启用"));
      }
      const badge = $("cr-service-badge");
      if (badge) {
        badge.textContent = localEnabled ? "就绪" : (remoteOnly ? "远端就绪" : (pending ? "处理中" : "未就绪"));
        badge.dataset.kind = enabled ? "npu" : (pending ? "pending" : "remote");
      }
      const detail = $("cr-service-detail");
      if (detail) detail.textContent = st.detail || "";

      const enableBtn = $("cr-enable-btn");
      const disableBtn = $("cr-disable-btn");
      if (enableBtn) {
        enableBtn.disabled = this._busy || localEnabled || !st.installed;
        enableBtn.textContent = this._busy && !localEnabled ? "正在启用…" : "启用本机决策模型";
        enableBtn.title = !st.installed
          ? "本机未安装决策模型（可直接选择下方局域网远端算力）"
          : (localEnabled ? "本机决策模型已启用" : "起一个本机决策模型实例（默认第一张 1828 协卡）");
      }
      if (disableBtn) {
        disableBtn.disabled = this._busy || (!localEnabled && !pending);
        disableBtn.textContent = this._busy && localEnabled ? "正在禁用…" : "禁用本机决策模型";
      }

      const note = $("cr-service-note");
      if (note) {
        if (st.instance_error) {
          note.textContent = st.instance_error;
          note.dataset.kind = "error";
        } else if (st.warning) {
          // ⚠️ 余量告警 —— **不是错误**：决策模型不再独占整卡，卡上挤只
          // 提示一句，让用户自己去算力页腾地方（估算是估算值，拦死反而不准）。
          note.textContent = st.warning;
          note.dataset.kind = "warn";
        } else {
          note.textContent = "";
          note.dataset.kind = "";
        }
      }

      const line = $("cr-status-line");
      if (line) line.textContent = enabled ? "已就绪" : (pending ? "处理中" : "未启用");
      const inline = $("cr-items-limit");
      if (inline && !inline.dataset.fixed) {
        inline.textContent = "上限 " + (st.max_items || MAX_ITEMS) + " 项";
        inline.dataset.fixed = "1";
      }

      const raw = $("data-content-review");
      if (raw) raw.textContent = JSON.stringify(st, null, 2);
    },

    // ------------------------------------------------------------------ //
    // 模型下拉
    // ------------------------------------------------------------------ //
    /**
     * 渲染决策模型下拉（0.8B / 4B）。
     *
     * 选项来自后端 ``status.models`` ⇒ **前端不写死任何标签**，标签的真源是
     * 模型目录里的 manifest（算力页上显示的那一份）。
     */
    renderModelSelect(st) {
      const sel = $("cr-model-select");
      if (!sel) return;
      const models = (st && st.models) || [];
      sel.innerHTML = "";
      if (!models.length) {
        sel.disabled = true;
        return;
      }
      // 当前选中项：优先用本地记住的；没有就用后端返回的那个（默认模型）。
      if (!models.some((m) => m.id === this._modelId)) {
        this._modelId = (st && st.model_id) || models[0].id;
      }
      models.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.id;
        const bits = [m.label || m.id];
        if (!m.installed && !m.remote_running) bits.push("（未安装）");
        else if (m.memory_mb) bits.push("（约 " + m.memory_mb + " MB）");
        if (m.local_running) bits.push("· 本机运行中");
        else if (m.remote_running) bits.push("· 远端运行中");
        else if (m.running) bits.push("· 运行中");
        opt.textContent = bits.join(" ");
        opt.disabled = !m.installed && !m.remote_running;
        if (m.id === this._modelId) opt.selected = true;
        sel.appendChild(opt);
      });
      sel.disabled = models.every((m) => !m.installed && !m.remote_running);

      const hint = $("cr-model-hint");
      if (hint) {
        const cur = models.find((m) => m.id === this._modelId);
        if (!cur) {
          hint.textContent = "";
        } else if (cur.remote_running && !cur.local_running) {
          hint.textContent = "局域网远端节点已运行该模型，可直接审查";
        } else if (!cur.installed) {
          hint.textContent = "本机没装这个模型";
        } else if (cur.memory_mb) {
          hint.textContent = "每份约 " + cur.memory_mb + " MB";
        } else {
          hint.textContent = "";
        }
      }
    },

    // ------------------------------------------------------------------ //
    // 审查维度列表（可增删）
    // ------------------------------------------------------------------ //
    addItem() {
      if (this._items.length >= MAX_ITEMS) {
        this.setRunNote("最多 " + MAX_ITEMS + " 项（模型上限）", "error");
        return;
      }
      this._items.push({ name: "", description: "" });
      saveItems(this._items);
      this.renderItems();
      // 焦点落到新加的那一项，省得用户再去点输入框
      const inputs = document.querySelectorAll("#cr-items .cr-item-name");
      const last = inputs[inputs.length - 1];
      if (last) last.focus();
    },

    renderItems() {
      const box = $("cr-items");
      if (!box) return;
      box.innerHTML = "";
      this._items.forEach((item, idx) => {
        const row = document.createElement("div");
        row.className = "cr-item-row";

        const name = document.createElement("input");
        name.type = "text";
        name.className = "cr-item-name";
        name.placeholder = "维度名（如：广告）";
        name.value = item.name || "";
        name.addEventListener("input", () => {
          this._items[idx].name = name.value;
          saveItems(this._items);
        });

        const desc = document.createElement("input");
        desc.type = "text";
        desc.className = "cr-item-desc";
        desc.placeholder = "说明（可选）：这一项具体指什么";
        desc.value = item.description || "";
        desc.addEventListener("input", () => {
          this._items[idx].description = desc.value;
          saveItems(this._items);
        });

        const del = document.createElement("button");
        del.type = "button";
        del.className = "vd-btn cr-item-del";
        del.textContent = "删除";
        del.addEventListener("click", () => {
          this._items.splice(idx, 1);
          saveItems(this._items);
          this.renderItems();
        });

        row.appendChild(name);
        row.appendChild(desc);
        row.appendChild(del);
        box.appendChild(row);
      });

      const badge = $("cr-items-badge");
      if (badge) {
        badge.textContent = this._items.length + " 项";
        badge.dataset.state = this._items.length ? "ok" : "idle";
      }
      const addBtn = $("cr-add-item");
      if (addBtn) addBtn.disabled = this._items.length >= MAX_ITEMS;
    },

    // ------------------------------------------------------------------ //
    // 图片
    // ------------------------------------------------------------------ //
    async pickImage(e) {
      const input = e && e.target;
      const file = input && input.files && input.files[0];
      if (!file) return;
      if (!/^image\//.test(file.type || "")) {
        this.setRunNote("请选择图片文件", "error");
        return;
      }
      try {
        const b64 = await fileToBase64(file);
        this._imageB64 = b64;
        this._imageName = file.name || "";
        const preview = $("cr-image-preview");
        if (preview) {
          preview.src = "data:image/jpeg;base64," + b64;
          preview.hidden = false;
        }
        const clear = $("cr-image-clear");
        if (clear) clear.hidden = false;
        const hint = $("cr-image-hint");
        if (hint) hint.textContent = this._imageName + "（已就绪）";
        this.setRunNote("", "");
      } catch (err) {
        this.setRunNote("图片读取失败：" + (err && err.message || err), "error");
      } finally {
        if (input) input.value = "";
      }
    },

    clearImage() {
      this._imageB64 = "";
      this._imageName = "";
      const preview = $("cr-image-preview");
      if (preview) {
        preview.removeAttribute("src");
        preview.hidden = true;
      }
      const clear = $("cr-image-clear");
      if (clear) clear.hidden = true;
      const hint = $("cr-image-hint");
      if (hint) hint.textContent = "可不选 —— 纯文字也能审查";
    },

    // ------------------------------------------------------------------ //
    // 审查
    // ------------------------------------------------------------------ //
    /**
     * 跑一次审查。
     *
     * ⚠️ **返回 true/false** —— 向导（applyWizardSnapshot）走完最后一步时要
     * 知道这次审查到底跑没跑成功：失败不能「静默成功」（向导显示完成、
     * 功能页却什么都没跑 ⇒ 用户只能猜）。
     */
    async run() {
      if (this._busy) return false;
      this._lastError = "";
      const items = this._items
        .map((i) => ({ name: (i.name || "").trim(), description: (i.description || "").trim() }))
        .filter((i) => i.name);
      if (!items.length) {
        this.setRunNote("请至少填写一个维度名", "error");
        this._lastError = "没有可用的审查维度";
        return false;
      }
      if (items.length > MAX_ITEMS) {
        this.setRunNote("最多 " + MAX_ITEMS + " 项（模型上限）", "error");
        this._lastError = "审查维度超过 " + MAX_ITEMS + " 项";
        return false;
      }
      const text = ($("cr-text") && $("cr-text").value || "").trim();
      if (!text && !this._imageB64) {
        this.setRunNote("请输入待审查的文字，或选择一张图片", "error");
        this._lastError = "没有待审查的文字或图片";
        return false;
      }

      this._busy = true;
      this.setRunNote("审查中…", "busy");
      const badge = $("cr-review-badge");
      if (badge) { badge.textContent = "审查中…"; badge.dataset.state = "busy"; }
      // ⚠️ **结果卡抬头那个徽章也要一起走** —— 它跟「待审查内容」卡的那个
      // 是**两个不同的元素**。以前只动了后者，结果卡抬头就永远停在模板里
      // 写死的「未审查」（结果其实渲染出来了，只有徽章不跟）。
      const resultBadge = $("cr-result-badge");
      if (resultBadge) {
        resultBadge.textContent = "审查中…";
        resultBadge.dataset.state = "busy";
      }
      const btn = $("cr-run-btn");
      if (btn) btn.disabled = true;
      // ⚠️ 上一轮的数字要**先清掉** —— 不然「审查中…」的时候上一轮的
      // 「9.10 s · 320 tok/s」还挂在那儿，看着像这一轮的结果。
      clearPerf($("cr-perf"));

      try {
        const r = await fetch(API + "/review", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            text: text,
            items: items,
            image_b64: this._imageB64 || "",
            model_id: window.getModelPickTarget?.("cr-infer-model-pick") || this._modelId || "",
          }),
        });
        const data = await r.json().catch(() => null);
        if (!r.ok) {
          const msg = (data && data.detail) || ("HTTP " + r.status);
          throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
        }
        this.renderResults(data);
        this.setRunNote("完成", "ok");
        if (badge) { badge.textContent = "完成"; badge.dataset.state = "ok"; }
        if (resultBadge) {
          resultBadge.textContent = "完成";
          resultBadge.dataset.state = "ok";
        }
        // ---- 推理性能：总耗时 + tokens/s（数字都是后端算好的） ----
        renderPerf($("cr-perf"), data);
        return true;
      } catch (err) {
        this._lastError = errText(err);
        this.setRunNote(errText(err), "error");
        if (badge) { badge.textContent = "失败"; badge.dataset.state = "error"; }
        if (resultBadge) {
          resultBadge.textContent = "失败";
          resultBadge.dataset.state = "error";
        }
        clearPerf($("cr-perf"));
        return false;
      } finally {
        this._busy = false;
        if (btn) btn.disabled = false;
      }
    },

    renderResults(data) {
      const box = $("cr-results");
      if (!box) return;
      box.innerHTML = "";
      const results = (data && data.results) || [];
      if (!results.length) {
        const p = document.createElement("p");
        p.className = "cr-empty";
        p.textContent = "没有返回任何维度的结果。";
        box.appendChild(p);
        return;
      }
      results.forEach((r) => {
        const pct = Math.max(0, Math.min(100, Math.round((r.probability || 0) * 100)));
        const row = document.createElement("div");
        row.className = "cr-result-row";
        if (pct >= 50) row.dataset.level = "high";
        else if (pct >= 20) row.dataset.level = "mid";
        else row.dataset.level = "low";

        const head = document.createElement("div");
        head.className = "cr-result-head";

        const name = document.createElement("span");
        name.className = "cr-result-name";
        name.textContent = r.name || "";
        head.appendChild(name);

        const val = document.createElement("span");
        val.className = "cr-result-pct";
        val.textContent = pct + "%";
        head.appendChild(val);

        const bar = document.createElement("div");
        bar.className = "cr-bar";
        const fill = document.createElement("div");
        fill.className = "cr-bar-fill";
        fill.style.width = pct + "%";
        bar.appendChild(fill);

        const desc = document.createElement("div");
        desc.className = "cr-result-desc";
        const bits = [];
        if (r.selected) bits.push("最符合");
        if (r.description) bits.push(r.description);
        if (r.symbol) bits.push("符号 " + r.symbol + (r.label ? "（" + r.label + "）" : ""));
        desc.textContent = bits.join(" · ");

        row.appendChild(head);
        row.appendChild(bar);
        if (desc.textContent) row.appendChild(desc);
        box.appendChild(row);
      });

      const meta = $("cr-result-meta");
      if (meta) {
        const bits = [];
        // ⚠️ choice 只能选一个 —— 把模型实际选中的那一类摆在最前面，
        // 否则用户只看到一排占比，得自己找最大的那条。
        if (data.selected) bits.push("判定 " + data.selected);
        if (data.elapsed_sec != null) bits.push(data.elapsed_sec + " 秒");
        if (data.has_image) bits.push("图文");
        else bits.push("纯文本");
        if (data.temperature != null) {
          bits.push("校准温度 " + Number(data.temperature).toFixed(4));
        }
        meta.textContent = bits.join(" · ");
      }
      const raw = $("data-content-review");
      if (raw) raw.textContent = JSON.stringify(data, null, 2);
    },

    // ------------------------------------------------------------------ //
    // 启停
    // ------------------------------------------------------------------ //
    async enable() {
      if (this._busy) return null;
      this._busy = true;
      // ⚠️ 不写死秒数 —— 4B 约 60 秒、0.8B 约 30 秒，写死一个数对另一个
      // 型号就是错的。
      this.setNote("正在启动决策模型（几十秒，请稍候）…", "busy");
      this.render(this.status || {});
      try {
        const st = await this._post(API + "/enable", { model_id: this._modelId });
        this.status = st;
        this._modelId = st.model_id || this._modelId;
        saveModelId(this._modelId);
        // ⚠️ 决策模型**不再独占整卡**（2026-11-19）⇒ 后端不再替用户停掉
        // 卡上的其它模型，只在显存可能不够时给一条 warning。
        const warning = (st && st.warning) || "";
        this.setNote(
          warning
            ? "决策模型已就绪 —— " + warning
            : "决策模型已就绪 —— 可以提交图文审查。",
          warning ? "warn" : "ok");
        return st;
      } catch (err) {
        this.setNote(errText(err), "error");
        await this.refresh().catch(() => {});
        throw err;
      } finally {
        this._busy = false;
        this.render(this.status || {});
      }
    },

    async disable() {
      if (this._busy) return null;
      this._busy = true;
      this.setNote("正在停止决策模型…", "busy");
      this.render(this.status || {});
      try {
        const st = await this._post(API + "/disable", { model_id: this._modelId });
        this.status = st;
        this.setNote("决策模型已禁用。", "ok");
        return st;
      } catch (err) {
        this.setNote(errText(err), "error");
        await this.refresh().catch(() => {});
        throw err;
      } finally {
        this._busy = false;
        this.render(this.status || {});
      }
    },

    // ------------------------------------------------------------------ //
    // 内部
    // ------------------------------------------------------------------ //
    async _post(url, body) {
      const r = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      const data = await r.json().catch(() => null);
      if (!r.ok) {
        const msg = (data && data.detail) || ("HTTP " + r.status);
        throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
      }
      return data;
    },

    setNote(text, kind) {
      const note = $("cr-service-note");
      if (!note) return;
      note.textContent = text || "";
      note.dataset.kind = kind || "";
    },

    setRunNote(text, kind) {
      const note = $("cr-run-note");
      if (!note) return;
      note.textContent = text || "";
      note.dataset.kind = kind || "";
    },
  };

  // ------------------------------------------------------------------ //
  // 向导（wizard）
  //
  // 框架只负责发事件、**不认识任何卡片字段**（见 core/wizard/state.js 的
  // 「字段渲染完 → 通知卡片」注释）⇒ 卡片自己往向导里塞东西：
  //
  //   · 「审查维度」步 —— **只读**地显示功能页当前的维度列表。维度是在
  //     功能页维护的（可增删），向导里**不可配、只能看**。框架没有
  //     「只读列表」这种字段类型 ⇒ wizard.json 里这一步是个**空表单步**，
  //     列表由卡片在 ``wizard:step-rendered`` 里注入。
  //   · 「待审查内容」步 —— 文字（textarea）+ 图片（image 字段）是框架
  //     原生字段，走通用路径（``_captureValues`` → ``opts.text`` /
  //     ``opts.image``）。
  //   · 「完成配置」步 —— 补一行「审查维度」摘要（框架的摘要只认字段值，
  //     维度不是字段 ⇒ 框架不会自己写）。
  // ------------------------------------------------------------------ //
  const WIZARD_APP_ID = "content-review";

  /** 向导容器（框架注入的 DOM，id = wd-wizard-root-<cardId>）。 */
  function wizardRoot() {
    return document.getElementById("wd-wizard-root-" + WIZARD_APP_ID);
  }

  function wizardBody() {
    const root = wizardRoot();
    if (root && typeof root.querySelector === "function") {
      const b = root.querySelector("#wd-wizard-body");
      if (b) return b;
    }
    return document.getElementById("wd-wizard-body");
  }

  /** 功能页当前的维度列表（向导里只读显示它）。 */
  function currentItems() {
    if (ContentReview._items && ContentReview._items.length) return ContentReview._items;
    const loaded = loadItems();
    ContentReview._items = loaded.items;
    return ContentReview._items || [];
  }

  /**
   * 向导「审查维度」步 —— 只读列表。
   *
   * ⚠️ **只读**：这里不放任何输入框 / 按钮 —— 维度在功能页增删，向导里
   * 只能看。放可编辑控件的话，用户会以为在向导里改的能生效（实际改的
   * 是功能页那份，改完就丢）。
   */
  function renderWizardDimensions() {
    const body = wizardBody();
    if (!body) return;
    // 切步会重建 body ⇒ 同一页可能重渲染 ⇒ 先清掉上一份
    if (typeof body.querySelectorAll === "function") {
      body.querySelectorAll(".cr-wiz-dims").forEach((n) => {
        if (n && typeof n.remove === "function") n.remove();
      });
    }
    const items = currentItems();
    const wrap = document.createElement("div");
    wrap.className = "cr-wiz-dims";
    wrap.id = "cr-wiz-dims";
    // ⚠️ **translate="no"** —— 维度名是**数据**（直接进模型 prompt），
    // 不是界面文案。框架的 translate.js 会把中文文本节点当界面文案翻一遍
    // ⇒ 界面语言是英语时维度名被翻掉，用户对不上自己在功能页写的维度。
    wrap.setAttribute("translate", "no");

    const head = document.createElement("div");
    head.className = "cr-wiz-dims-head";
    const cnt = document.createElement("span");
    cnt.className = "cr-wiz-dims-count";
    cnt.textContent = items.length + " 项";
    head.appendChild(cnt);
    const hint = document.createElement("span");
    hint.className = "cr-wiz-dims-hint";
    hint.textContent = "维度在功能页维护 —— 向导里只读，不能改";
    head.appendChild(hint);
    wrap.appendChild(head);

    if (!items.length) {
      const empty = document.createElement("p");
      empty.className = "cr-wiz-dims-empty";
      empty.textContent =
        "功能页还没有审查维度 —— 回到功能页「审查维度」里添加，否则审查跑不起来。";
      wrap.appendChild(empty);
    } else {
      const list = document.createElement("div");
      list.className = "cr-wiz-dims-list";
      items.forEach((it) => {
        const row = document.createElement("div");
        row.className = "cr-wiz-dims-item";
        const nm = document.createElement("span");
        nm.className = "cr-wiz-dims-name";
        nm.textContent = it.name || "（未命名）";
        row.appendChild(nm);
        if (it.description) {
          const ds = document.createElement("span");
          ds.className = "cr-wiz-dims-desc";
          ds.textContent = it.description;
          row.appendChild(ds);
        }
        list.appendChild(row);
      });
      wrap.appendChild(list);
    }
    body.appendChild(wrap);
  }

  /** 向导「完成配置」步 —— 补一行「审查维度」摘要。 */
  function renderWizardFinishSummary() {
    const body = wizardBody();
    if (!body) return;
    const items = currentItems();
    const row = document.createElement("div");
    row.className = "wd-wizard-summary-row";
    row.id = "cr-wiz-summary-dims";
    const k = document.createElement("span");
    k.textContent = "审查维度:";
    const v = document.createElement("span");
    v.className = "wd-wizard-summary-val";
    v.textContent = items.length + " 项（只读 · 来自功能页）";
    row.appendChild(k);
    row.appendChild(v);
    let summary = null;
    if (typeof body.querySelector === "function") {
      summary = body.querySelector(".wd-wizard-summary");
    }
    if (summary) summary.appendChild(row);
    else body.appendChild(row);
  }

  /**
   * 把向导里选的图片（data URL）灌进功能页的「待审查内容」。
   *
   * ⚠️ 向导的图片字段给的是**原始 data URL**（可能几 MB 的 PNG/WebP），
   * 而功能页那张图是**缩到 1280 长边的 JPEG** ⇒ 这里补一次同样的缩放，
   * 免得把原图直接塞给后端（后端上限 8 MB，模型只看 384×384）。
   * 缩放失败（非浏览器环境 / 解码失败）就用原图 —— 后端 cv2 能解
   * PNG/JPEG/WebP。
   */
  async function setImageFromDataUrl(dataUrl) {
    const s = String(dataUrl || "");
    const m = /^data:[^;,]*;base64,(.*)$/s.exec(s);
    if (!m) return false;
    const raw = m[1];
    let b64 = raw;
    try {
      b64 = await shrinkToJpegBase64(s);
    } catch (_) {
      b64 = raw;
    }
    ContentReview._imageB64 = b64;
    ContentReview._imageName = "向导选择的图片";
    const preview = document.getElementById("cr-image-preview");
    if (preview) {
      preview.src = s;
      preview.hidden = false;
    }
    const clear = document.getElementById("cr-image-clear");
    if (clear) clear.hidden = false;
    const hint = document.getElementById("cr-image-hint");
    if (hint) hint.textContent = "已从向导带入图片";
    return true;
  }

  /** data URL → 缩到 MAX_IMAGE_EDGE 的 JPEG base64（与功能页同一口径）。 */
  function shrinkToJpegBase64(dataUrl) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onerror = () => reject(new Error("图片解码失败"));
      img.onload = () => {
        try {
          const scale = Math.min(1, MAX_IMAGE_EDGE / Math.max(img.width, img.height));
          const w = Math.max(1, Math.round(img.width * scale));
          const h = Math.max(1, Math.round(img.height * scale));
          const canvas = document.createElement("canvas");
          canvas.width = w;
          canvas.height = h;
          canvas.getContext("2d").drawImage(img, 0, 0, w, h);
          resolve(canvas.toDataURL("image/jpeg", JPEG_QUALITY).split(",")[1]);
        } catch (e) {
          reject(e);
        }
      };
      img.src = dataUrl;
    });
  }

  // ------------------------------------------------------------------ //
  // 小工具
  // ------------------------------------------------------------------ //
  /** 图片 → base64（先缩到 MAX_IMAGE_EDGE 再转 JPEG，省流量）。 */
  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error("文件读取失败"));
      reader.onload = () => {
        const img = new Image();
        img.onerror = () => reject(new Error("图片解码失败"));
        img.onload = () => {
          const scale = Math.min(1, MAX_IMAGE_EDGE / Math.max(img.width, img.height));
          const w = Math.max(1, Math.round(img.width * scale));
          const h = Math.max(1, Math.round(img.height * scale));
          const canvas = document.createElement("canvas");
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext("2d");
          ctx.drawImage(img, 0, 0, w, h);
          // JPEG 去掉 alpha（决策模型的视觉输入是 RGB）
          resolve(canvas.toDataURL("image/jpeg", JPEG_QUALITY).split(",")[1]);
        };
        img.src = reader.result;
      };
      reader.readAsDataURL(file);
    });
  }

  /**
   * 读上次选的决策模型 id。
   *
   * ⚠️ **读到的不一定还在**（模型被卸载了 / 后端换了默认）⇒ 不在这里校验，
   * 交给 :meth:`renderModelSelect` 对着后端给的列表校正。
   */
  function loadModelId() {
    try {
      return localStorage.getItem(LS_MODEL_KEY) || "";
    } catch (_) {
      return "";
    }
  }

  /** 记住选中的决策模型 id。 */
  function saveModelId(id) {
    try {
      if (id) localStorage.setItem(LS_MODEL_KEY, id);
      else localStorage.removeItem(LS_MODEL_KEY);
    } catch (_) { /* 存不了就算了，不影响功能 */ }
  }

  /**
   * 读本地存的维度列表，并做**默认维度增量迁移**。
   *
   * 存储格式（2026-11-17 起）：
   *   { "v": 2, "items": [...], "known": ["广告", ...] }
   * 旧格式（裸数组）仍然认 —— 那种情况按「上一版默认名」处理，
   * 于是只补真正新增的那几项，用户自己删/改过的旧维度不受影响。
   *
   * 返回 { items, notice }：notice 是给用户看的一句提示（有新增时才有）。
   */
  function loadItems() {
    let store = null;
    try {
      const raw = localStorage.getItem(LS_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          // 旧格式：裸数组（没有版本信息）
          store = { items: parsed, known: PREV_DEFAULT_NAMES.slice() };
        } else if (parsed && Array.isArray(parsed.items)) {
          store = {
            items: parsed.items,
            known: Array.isArray(parsed.known) ? parsed.known : PREV_DEFAULT_NAMES.slice(),
          };
        }
      }
    } catch (_) { /* 坏了就当没存过 */ }

    // 从来没存过 ⇒ 直接给全套默认维度
    if (!store) {
      return { items: DEFAULT_ITEMS.map((x) => ({ ...x })), notice: "" };
    }

    const items = store.items
      .filter((x) => x && typeof x === "object")
      .slice(0, MAX_ITEMS)
      .map((x) => ({ name: String(x.name || ""), description: String(x.description || "") }));

    // 增量迁移：把这一版新增的默认维度补到列表末尾。
    const known = store.known.length ? store.known : PREV_DEFAULT_NAMES;
    const existing = new Set(items.map((x) => x.name).filter(Boolean));
    const fresh = DEFAULT_ITEMS.filter((d) => known.indexOf(d.name) < 0 && !existing.has(d.name));

    let added = 0;
    let skipped = 0;
    fresh.forEach((d) => {
      if (items.length >= MAX_ITEMS) { skipped++; return; }
      items.push({ ...d });
      existing.add(d.name);
      added++;
    });

    let notice = "";
    if (added) {
      notice = "已自动补充 " + added + " 个新的默认维度（"
        + fresh.slice(0, added).map((d) => d.name).join("、") + "）";
    }
    if (skipped) {
      notice += (notice ? "；" : "") + "已达 " + MAX_ITEMS + " 项上限，其余 " + skipped + " 项未自动添加";
    }

    // 把迁移结果写回去（顺带把 known 更新成当前默认名 ⇒ 下次不再重复补）
    if (added || skipped) saveItems(items);

    return { items: items, notice: notice };
  }

  function saveItems(items) {
    try {
      localStorage.setItem(LS_KEY, JSON.stringify({
        v: STORE_VERSION,
        items: items,
        known: DEFAULT_ITEMS.map((x) => x.name),
      }));
    } catch (_) { /* 配额满了就算了 */ }
  }

  // ------------------------------------------------------------------ //
  // 推理性能显示（总耗时 + tokens/s）
  //
  // ⚠️ **前端一个数都不算**（用户明确要求：不要在 JS 端计时）。
  //
  //   · ``elapsed_sec``       —— 后端算好的端到端耗时（秒）
  //   · ``tokens_per_second`` —— 后端算好的主吞吐（tokens/s）
  //
  // ⚠️ 决策模型是 **prefill-only**（每个字段跑一次 max_new_tokens=1 的
  // 推理）⇒ 解码 token 恒为 0 ⇒ 那个 tokens/s 是**预填充速率**（提示词
  // 处理速度），不是生成速度。
  //
  // 这里只做**显示格式化**，不做任何计时或换算。
  // ------------------------------------------------------------------ //
  function renderPerf(el, data) {
    if (!el) return;
    const src = data || {};
    const elapsed = Number(src.elapsed_sec);
    const tps = Number(src.tokens_per_second);
    const perf = src.perf || {};

    const bits = [];
    if (Number.isFinite(elapsed)) bits.push(elapsed.toFixed(2) + " s");
    if (tps > 0) bits.push(tps.toFixed(1) + " tok/s");
    if (!bits.length) {
      clearPerf(el);
      return;
    }
    el.textContent = "总耗时 " + bits.join(" · ");
    el.hidden = false;
    // 悬停给细账：token 数与两段耗时（也是后端给的原始数）
    const detail = [];
    if (perf.prefill_tokens) {
      detail.push("预填充 " + perf.prefill_tokens + " token");
    }
    if (perf.decode_tokens) {
      detail.push("解码 " + perf.decode_tokens + " token");
    }
    if (perf.prefill_ms) {
      detail.push("预填充耗时 " + Number(perf.prefill_ms).toFixed(0) + " ms");
    }
    if (perf.llm_latency_ms) {
      detail.push("LLM 延迟 " + Number(perf.llm_latency_ms).toFixed(0) + " ms");
    }
    el.title = detail.join(" · ");
  }

  function clearPerf(el) {
    if (!el) return;
    el.textContent = "";
    el.title = "";
    el.hidden = true;
  }

  function errText(err) {
    const raw = (err && err.message) ? err.message : String(err || "");
    // FastAPI 的 422 是 detail 数组 —— 直接显示 JSON 太丑，提取第一条。
    try {
      const arr = JSON.parse(raw);
      if (Array.isArray(arr) && arr.length && arr[0] && arr[0].msg) {
        return arr[0].msg;
      }
    } catch (_) { /* 不是 JSON，原样显示 */ }
    return raw || "未知错误";
  }

  ContentReview.init();

  // ------------------------------------------------------------------ *
  // 向导完成回调
  //
  // 向导走完 = 用户已经明确要用这张卡 —— 所以**直接启用**决策模型，
  // 不用再让用户回功能页点一次「启用」。
  //
  // 失败要抛出去：向导的 finish 步会把它显示成错误（并给「重新开启模型」
  // 的重试入口），而不是「向导显示完成、功能页却没生效」。
  // ------------------------------------------------------------------ *
  window.ImApp_content_review = window.ImApp_content_review || {};
  // ⚠️ **暴露实例是为了自检**（``scripts/verify_content_review_card.py`` 用
  // dukpy 真跑 app.js 时要能调 ``run()``，好断言「结果卡徽章会跟着走」）。
  // 框架只用 ``applyWizardSnapshot``，不会遍历这个命名空间里的其它属性。
  window.ImApp_content_review.app = ContentReview;
  window.ImApp_content_review.applyWizardSnapshot = async function (opts) {
    opts = opts || {};
    try {
      // ---- 1. 向导里填的「待审查内容」搬回功能页 ----
      //
      // 向导的「待审查内容」是**功能页那两个输入框的镜像**（文字 + 图片）
      // ⇒ 走完向导，内容直接落在功能页上，用户不用再抄一遍。
      let hasContent = false;
      if (opts.text) {
        const ta = document.getElementById("cr-text");
        if (ta) {
          ta.value = String(opts.text);
          hasContent = true;
        }
      }
      if (opts.image) {
        const ok = await setImageFromDataUrl(String(opts.image));
        hasContent = hasContent || ok;
      }

      // ---- 2. 决策模型：能认领就认领，否则起一个 ----
      //
      // ⚠️ **向导可能刚启了另一个型号**（向导按 wizard.json 的候选列表挑
      // 「第一个已装的」，未必是用户在下拉里选的那个）⇒ 先认下来：哪个决策
      // 模型正在跑就用哪个，**不要**再起一个 —— 两个型号各占一份显存，
      // 用户以为只开了一个。
      const st = await ContentReview.refresh();
      const running = ((st && st.models) || []).find((m) => m.running);
      let enabled = false;
      if (running) {
        ContentReview._modelId = running.id;
        saveModelId(running.id);
        ContentReview.render(st);
        enabled = true;
      } else {
        // 一个都没跑 ⇒ 起用户选的那个（没选过就是默认）。
        const out = await ContentReview.enable();
        enabled = !!(out && out.enabled);
      }
      if (!enabled) throw new Error("启用决策模型失败");

      // ---- 3. 填了内容 ⇒ 直接跑一次审查（向导走完就有结果）----
      //
      // ⚠️ **失败要抛出去** —— 向导显示「完成配置」、功能页却什么都没跑，
      // 用户只能猜（这正是 wizard-start.js 当初要治的病）。
      let reviewed = false;
      if (hasContent) {
        const ok = await ContentReview.run();
        if (!ok) {
          throw new Error("审查没跑成功 —— "
            + (ContentReview._lastError || "看功能页提示"));
        }
        reviewed = true;
      }
      return { enabled: true, reviewed: reviewed };
    } catch (err) {
      throw new Error("start_failed:" + errText(err));
    }
  };

  // 向导：框架渲染完一步就发这个事件 ⇒ 卡片往自己的步骤里塞东西。
  // ⚠️ 必须监听 window：框架是 window.dispatchEvent(...)，事件路径只有
  // [window] —— 挂在 document 上的监听器永远收不到。
  window.addEventListener("wizard:step-rendered", (ev) => {
    const d = ev && ev.detail;
    if (!d || d.appId !== WIZARD_APP_ID) return;
    if (d.stepId === "dims") {
      renderWizardDimensions();
    } else if (d.stepId === "finish") {
      renderWizardFinishSummary();
    }
  });

})();
