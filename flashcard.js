// flashcard.js - Module Học Flashcard N2 (Kiểu Widget Matcha) Đồng Bộ 3 Chiều với Anki Desktop & Widget PC qua Firebase E2EE

class JLPTFlashcardModule {
  constructor(app) {
    this.app = app;
    this.snapshotKey = "jlpt_fc_snapshot_v1";
    this.pendingKey = "jlpt_fc_pending_ops_v1";
    this.prefsKey = "jlpt_fc_prefs_v1";

    this.prefs = this.loadPrefs();
    this.snapshot = this.loadSnapshot();
    this.pendingOps = this.loadPendingOps();

    this.activeDeck = this.prefs.activeDeck || "vocab";
    this.practiceMode = false;
    this.isFlipped = false;
    this.isSyncing = false;
    this.lastSyncMsg = "";
    this.pushTimer = null;

    // Trạng thái hộp thoại "Danh sách hôm nay" (xem trước / xem lại)
    this.showTodayModal = false;
    this.todayModalTab = "upcoming"; // upcoming | studied
    this.todayHideMeaning = false;
    this.todaySearch = "";

    // Hàng đợi phiên hiện tại
    this.queues = { vocab: [], grammar: [] };
    this.practiceQueue = [];
    this.practiceTotal = 0;
    this.practiceRemembered = 0;
    this.currentCardItem = null;

    this.audioEl = new Audio();
    this.audioEl.preload = "auto";

    this.rebuildQueuesFromSnapshot();
    this.bindKeyboard();
    this.bindPageLifecycle();
  }

  // ------------------------------------------------------------------
  // Lưu trữ cục bộ
  // ------------------------------------------------------------------
  loadPrefs() {
    try {
      const raw = localStorage.getItem(this.prefsKey);
      if (raw) {
        const p = JSON.parse(raw);
        return {
          activeDeck: p.activeDeck || "vocab",
          theme: p.theme || "matcha",
          autoPlayAudio: p.autoPlayAudio !== false
        };
      }
    } catch (e) {}
    return { activeDeck: "vocab", theme: "matcha", autoPlayAudio: true };
  }

  savePrefs() {
    try {
      localStorage.setItem(this.prefsKey, JSON.stringify(this.prefs));
    } catch (e) {}
  }

  loadSnapshot() {
    try {
      const raw = localStorage.getItem(this.snapshotKey);
      if (raw) return JSON.parse(raw);
    } catch (e) {}
    return null;
  }

  saveSnapshot() {
    try {
      if (this.snapshot) {
        localStorage.setItem(this.snapshotKey, JSON.stringify(this.snapshot));
      }
    } catch (e) {}
  }

  loadPendingOps() {
    try {
      const raw = localStorage.getItem(this.pendingKey);
      if (raw) {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr)) return arr;
      }
    } catch (e) {}
    return [];
  }

  savePendingOps() {
    try {
      localStorage.setItem(this.pendingKey, JSON.stringify(this.pendingOps));
    } catch (e) {}
  }

  // ------------------------------------------------------------------
  // Dữ liệu thẻ từ data/flashcards_n2.js
  // ------------------------------------------------------------------
  getCatalog() {
    return window.JLPT_FLASHCARDS || { decks: [], cards: {}, audioBase: "audio/flashcards/" };
  }

  getCardData(cardId) {
    const cat = this.getCatalog();
    return cat.cards ? cat.cards[String(cardId)] || null : null;
  }

  // ------------------------------------------------------------------
  // Xây dựng hàng đợi từ Snapshot PC + Pending Ops chưa đẩy lên Anki
  // ------------------------------------------------------------------
  rebuildQueuesFromSnapshot() {
    const cat = this.getCatalog();
    const deckKeys = ["vocab", "grammar"];

    // Gom trạng thái các thẻ đã chấm trên điện thoại (chưa được PC xác nhận)
    const lastOpByCard = {};
    for (const op of this.pendingOps) {
      lastOpByCard[String(op.cardId)] = op;
    }

    for (const dk of deckKeys) {
      const snapDeck = this.snapshot && this.snapshot.decks ? this.snapshot.decks[dk] : null;
      if (snapDeck && Array.isArray(snapDeck.queue)) {
        const list = [];
        for (const item of snapDeck.queue) {
          const cid = String(item.id);
          const pending = lastOpByCard[cid];
          if (pending && pending.ease >= 2) {
            // Đã chấm Khó/Tốt/Dễ trên điện thoại -> bỏ qua khỏi hàng đợi hôm nay
            continue;
          }
          list.push({
            id: Number(item.id),
            qType: pending && pending.ease === 1 ? "learn" : (item.qType || "review"),
            intervals: Array.isArray(item.intervals) ? item.intervals : ["10ph", "1ng", "4ng", "7ng"]
          });
        }
        this.queues[dk] = list;
      } else {
        // Fallback offline/chưa sync lần đầu: lấy 15 thẻ đầu (vocab) hoặc 5 thẻ đầu (grammar)
        const meta = (cat.decks || []).find(d => d.key === dk);
        const ids = meta && Array.isArray(meta.cardIds) ? meta.cardIds : [];
        const limit = dk === "vocab" ? 15 : 5;
        const list = [];
        for (const id of ids) {
          const pending = lastOpByCard[String(id)];
          if (pending && pending.ease >= 2) continue;
          list.push({
            id: Number(id),
            qType: pending && pending.ease === 1 ? "learn" : "new",
            intervals: ["1ph", "6ph", "10ph", "4ng"]
          });
          if (list.length >= limit) break;
        }
        this.queues[dk] = list;
      }
    }

    this.updateTabBadge();
  }

  getDeckCounts(deckKey) {
    const q = this.queues[deckKey] || [];
    let newCnt = 0, learnCnt = 0, revCnt = 0;
    for (const item of q) {
      if (item.qType === "new") newCnt++;
      else if (item.qType === "learn") learnCnt++;
      else revCnt++;
    }
    return { newCount: newCnt, learnCount: learnCnt, reviewCount: revCnt, total: q.length };
  }

  updateTabBadge() {
    const badge = document.getElementById("fc-tab-badge");
    if (!badge) return;
    const total = this.getDeckCounts("vocab").total + this.getDeckCounts("grammar").total;
    if (total > 0) {
      badge.textContent = total;
      badge.style.display = "inline-flex";
    } else {
      badge.style.display = "none";
    }
  }

  // ------------------------------------------------------------------
  // Đồng bộ Firebase E2EE (dùng chung Sync ID & Passphrase với cloud_sync.js)
  // ------------------------------------------------------------------
  getCloudSync() {
    return this.app && this.app.cloudSync ? this.app.cloudSync : null;
  }

  isCloudConfigured() {
    const cs = this.getCloudSync();
    return !!(cs && cs.config && cs.config.enabled && cs.config.syncId && cs.config.passphrase);
  }

  async getAnkiNodeUrl(subpath) {
    const cs = this.getCloudSync();
    const userHash = await cs.hashId(cs.config.syncId);
    return `${cs.getEndpointUrl()}/jlpt_users/${userHash}_anki_${subpath}.json`;
  }

  async syncWithCloud(silent = false) {
    if (this.isSyncing) return false;
    if (!this.isCloudConfigured()) {
      if (!silent) {
        this.lastSyncMsg = "Chưa bật Đồng Bộ Cloud";
        this.render();
      }
      return false;
    }

    const cs = this.getCloudSync();
    this.isSyncing = true;
    if (!silent) {
      this.lastSyncMsg = "Đang đồng bộ...";
      this.renderStatusOnly();
    }

    try {
      // 1. Tải Snapshot mới nhất từ Widget PC
      const snapUrl = await this.getAnkiNodeUrl("snapshot");
      const snapRes = await fetch(snapUrl, { cache: "no-store" });
      if (snapRes.ok) {
        const encSnap = await snapRes.json();
        if (encSnap && encSnap.ciphertext) {
          const decSnap = await cs.decrypt(encSnap, cs.config.passphrase);
          if (decSnap && decSnap.decks) {
            this.snapshot = decSnap;
            this.saveSnapshot();

            // Dọn các pendingOps mà PC đã xác nhận chấm vào Anki Desktop
            const appliedSet = new Set(decSnap.appliedOpIds || []);
            if (appliedSet.size > 0 && this.pendingOps.length > 0) {
              const beforeLen = this.pendingOps.length;
              this.pendingOps = this.pendingOps.filter(op => !appliedSet.has(String(op.opId)));
              if (this.pendingOps.length !== beforeLen) {
                this.savePendingOps();
              }
            }
          }
        }
      }

      // 2. Gộp & đẩy pendingOps của điện thoại lên Firebase để sáng mai Widget PC kéo về chấm Anki
      await this.pushPendingOps(false);

      this.rebuildQueuesFromSnapshot();
      this.pickCurrentCardIfNeeded();

      const nowStr = this.formatTime(Date.now());
      this.lastSyncMsg = `Đã đồng bộ ${nowStr}`;
      this.render();
      return true;
    } catch (err) {
      console.warn("[Flashcard CloudSync]", err);
      this.lastSyncMsg = "Lỗi đồng bộ Cloud";
      this.renderStatusOnly();
      return false;
    } finally {
      this.isSyncing = false;
    }
  }

  async pushPendingOps(useKeepalive = false) {
    if (!this.isCloudConfigured()) return false;
    const cs = this.getCloudSync();
    try {
      const pendingUrl = await this.getAnkiNodeUrl("pending_ops");

      // Đọc danh sách hiện có trên Cloud để gộp an toàn (nếu dùng nhiều thiết bị)
      let mergedMap = {};
      if (!useKeepalive) {
        try {
          const r = await fetch(pendingUrl, { cache: "no-store" });
          if (r.ok) {
            const enc = await r.json();
            if (enc && enc.ciphertext) {
              const dec = await cs.decrypt(enc, cs.config.passphrase);
              if (dec && Array.isArray(dec.ops)) {
                const appliedSet = new Set((this.snapshot && this.snapshot.appliedOpIds) || []);
                for (const op of dec.ops) {
                  if (op && op.opId && !appliedSet.has(String(op.opId))) {
                    mergedMap[String(op.opId)] = op;
                  }
                }
              }
            }
          }
        } catch (e) {}
      }

      for (const op of this.pendingOps) {
        if (op && op.opId) mergedMap[String(op.opId)] = op;
      }

      const mergedOps = Object.values(mergedMap).sort((a, b) => (a.reviewedAt || 0) - (b.reviewedAt || 0));
      if (mergedOps.length !== this.pendingOps.length) {
        this.pendingOps = mergedOps;
        this.savePendingOps();
      }

      // Chỉ PUT khi có ops hoặc khi cần dọn
      if (mergedOps.length === 0 && useKeepalive) return true;

      const encPayload = await cs.encrypt({ ops: mergedOps }, cs.config.passphrase);
      const bodyStr = JSON.stringify(encPayload);
      const opts = {
        method: "PUT",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: bodyStr
      };
      if (useKeepalive && bodyStr.length < 60000) {
        opts.keepalive = true;
      }
      const putRes = await fetch(pendingUrl, opts);
      return putRes.ok;
    } catch (err) {
      console.warn("[Flashcard pushPendingOps]", err);
      return false;
    }
  }

  schedulePushPendingOps() {
    if (this.pushTimer) clearTimeout(this.pushTimer);
    this.pushTimer = setTimeout(() => {
      this.pushPendingOps(false).then(() => this.renderStatusOnly());
    }, 900);
  }

  bindPageLifecycle() {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden" && this.pendingOps.length > 0) {
        this.pushPendingOps(true);
      }
    });
  }

  // ------------------------------------------------------------------
  // Điều khiển phiên học & chấm thẻ
  // ------------------------------------------------------------------
  async ensureFlashcardsLoaded() {
    if (window.JLPT_FLASHCARDS) return true;
    if (this.app && typeof this.app.loadScriptOnce === "function") {
      await this.app.loadScriptOnce("data/flashcards_n2.js");
      this.rebuildQueuesFromSnapshot();
      return !!window.JLPT_FLASHCARDS;
    }
    return false;
  }

  onTabActivated() {
    if (!window.JLPT_FLASHCARDS) {
      const root = document.getElementById("flashcard-app-root");
      if (root) {
        root.innerHTML = `<div style="text-align:center; padding:3rem 1rem; color:var(--text-sub);"><i class="fas fa-spinner fa-spin" style="font-size:1.5rem; margin-bottom:0.75rem; display:block;"></i>Đang tải bộ 1.214 thẻ Flashcard N2...</div>`;
      }
      this.ensureFlashcardsLoaded()
        .then(() => {
          this.pickCurrentCardIfNeeded();
          this.render();
          if (this.isCloudConfigured() && !this.isSyncing) {
            this.syncWithCloud(true);
          }
        })
        .catch(() => {
          if (root) {
            root.innerHTML = `<div style="text-align:center; padding:3rem 1rem; color:var(--error);">Không thể tải dữ liệu Flashcard. Vui lòng kiểm tra mạng và thử lại.</div>`;
          }
        });
      return;
    }
    this.pickCurrentCardIfNeeded();
    this.render();
    // Tự động đồng bộ nhẹ với Cloud khi mở tab Flashcard
    if (this.isCloudConfigured() && !this.isSyncing) {
      this.syncWithCloud(true);
    }
  }

  selectDeck(deckKey) {
    if (this.activeDeck === deckKey && !this.practiceMode) return;
    this.activeDeck = deckKey;
    this.prefs.activeDeck = deckKey;
    this.savePrefs();
    this.practiceMode = false;
    this.isFlipped = false;
    this.currentCardItem = null;
    this.stopAudio();
    this.pickCurrentCardIfNeeded();
    this.render();
    if (this.prefs.autoPlayAudio) this.playCurrentAudio("word");
  }

  togglePracticeMode() {
    this.stopAudio();
    if (this.practiceMode) {
      this.practiceMode = false;
      this.isFlipped = false;
      this.currentCardItem = null;
      this.pickCurrentCardIfNeeded();
      this.render();
      return;
    }

    const snapDeck = this.snapshot && this.snapshot.decks ? this.snapshot.decks[this.activeDeck] : null;
    const hardList = snapDeck && Array.isArray(snapDeck.hardCards) ? snapDeck.hardCards : [];
    if (hardList.length === 0) {
      alert("Hiện chưa có thẻ hay quên nào trong bộ này (hoặc bạn cần đồng bộ từ Widget PC ít nhất 1 lần).");
      return;
    }

    this.practiceMode = true;
    this.practiceQueue = hardList.map(h => ({
      id: Number(h.id),
      qType: "hard",
      lapses: h.lapses || 0,
      again: h.again || 0,
      intervals: []
    }));
    // Xáo trộn nhẹ
    for (let i = this.practiceQueue.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [this.practiceQueue[i], this.practiceQueue[j]] = [this.practiceQueue[j], this.practiceQueue[i]];
    }
    this.practiceTotal = this.practiceQueue.length;
    this.practiceRemembered = 0;
    this.isFlipped = false;
    this.currentCardItem = this.practiceQueue[0] || null;
    this.render();
    if (this.prefs.autoPlayAudio) this.playCurrentAudio("word");
  }

  pickCurrentCardIfNeeded() {
    if (this.practiceMode) {
      this.currentCardItem = this.practiceQueue[0] || null;
      return;
    }
    const q = this.queues[this.activeDeck] || [];
    if (!this.currentCardItem || !q.some(x => x.id === this.currentCardItem.id)) {
      this.currentCardItem = q[0] || null;
      this.isFlipped = false;
    }
  }

  flipCard() {
    if (!this.currentCardItem || this.isFlipped) return;
    this.isFlipped = true;
    this.render();
  }

  answerCard(ease) {
    if (!this.currentCardItem || !this.isFlipped) return;
    this.stopAudio();

    if (this.practiceMode) {
      const cur = this.practiceQueue.shift();
      if (ease === 1) {
        // Quên -> chèn lại sau 2-3 thẻ để ôn tiếp
        const pos = Math.min(3, this.practiceQueue.length);
        this.practiceQueue.splice(pos, 0, cur);
      } else {
        this.practiceRemembered++;
      }
      this.currentCardItem = this.practiceQueue[0] || null;
      this.isFlipped = false;
      this.render();
      if (this.currentCardItem && this.prefs.autoPlayAudio) {
        this.playCurrentAudio("word");
      }
      return;
    }

    const q = this.queues[this.activeDeck] || [];
    const idx = q.findIndex(x => x.id === this.currentCardItem.id);
    const item = idx >= 0 ? q.splice(idx, 1)[0] : this.currentCardItem;

    // Ghi nhận sự kiện chấm thẻ để đẩy về Anki Desktop
    const now = Date.now();
    const op = {
      opId: `${now}_${item.id}_${ease}_${Math.random().toString(36).slice(2, 6)}`,
      cardId: Number(item.id),
      deckKey: this.activeDeck,
      ease: Number(ease),
      reviewedAt: now
    };
    this.pendingOps.push(op);
    this.savePendingOps();

    if (ease === 1) {
      // Lại (Again) -> chèn lại sau vài thẻ trong phiên hiện tại (giống bước học lại của Anki)
      const reItem = {
        ...item,
        qType: "learn",
        intervals: ["<1ph", "<10ph", "1ng", "2ng"]
      };
      const insertPos = Math.min(3, q.length);
      q.splice(insertPos, 0, reItem);
    }

    this.currentCardItem = q[0] || null;
    this.isFlipped = false;
    this.updateTabBadge();
    this.render();

    // Đẩy hàng đợi pending_ops lên Firebase ngay
    this.schedulePushPendingOps();

    if (this.currentCardItem && this.prefs.autoPlayAudio) {
      this.playCurrentAudio("word");
    }
  }

  // ------------------------------------------------------------------
  // Âm thanh & Giao diện phụ
  // ------------------------------------------------------------------
  stopAudio() {
    try {
      this.audioEl.pause();
      this.audioEl.currentTime = 0;
    } catch (e) {}
  }

  playCurrentAudio(kind = "word") {
    if (!this.currentCardItem) return;
    this.playCardAudioById(this.currentCardItem.id, kind);
  }

  playCardAudioById(cardId, kind = "word") {
    const card = this.getCardData(cardId);
    if (!card) return;
    const fname = kind === "example" ? card.exAudio : (card.audio || card.exAudio);
    if (!fname) return;
    const base = this.getCatalog().audioBase || "audio/flashcards/";
    this.stopAudio();
    this.audioEl.src = base + fname;
    this.audioEl.play().catch(() => {});
  }

  // ------------------------------------------------------------------
  // Danh sách thẻ hôm nay (Sẽ học & Đã học) cho cả Từ vựng lẫn Ngữ pháp
  // ------------------------------------------------------------------
  getAnkiTodayKey() {
    const d = new Date();
    if (d.getHours() < 4) d.setDate(d.getDate() - 1);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  getTodayLists(deckKey) {
    const upcoming = (this.queues[deckKey] || []).map(item => ({
      id: Number(item.id),
      qType: item.qType || "review"
    }));

    const studiedMap = new Map();
    const snapDeck = this.snapshot && this.snapshot.decks ? this.snapshot.decks[deckKey] : null;
    const todayKey = this.getAnkiTodayKey();

    // 1. Các thẻ đã học hôm nay từ Anki Desktop (rated:1)
    if (snapDeck && Array.isArray(snapDeck.studiedTodayIds) && (!this.snapshot.dayKey || this.snapshot.dayKey === todayKey)) {
      for (const cid of snapDeck.studiedTodayIds) {
        studiedMap.set(Number(cid), { id: Number(cid), source: "anki" });
      }
    }

    // 2. Gộp thêm các thẻ vừa học hôm nay trên điện thoại (pendingOps)
    for (const op of this.pendingOps) {
      if (op.deckKey !== deckKey) continue;
      const cid = Number(op.cardId);
      studiedMap.set(cid, { id: cid, source: "mobile", lastEase: op.ease });
    }

    return {
      upcoming,
      studied: Array.from(studiedMap.values())
    };
  }

  openTodayModal(tab = null) {
    if (tab) {
      this.todayModalTab = tab;
    } else {
      const lists = this.getTodayLists(this.activeDeck);
      this.todayModalTab = lists.upcoming.length > 0 ? "upcoming" : "studied";
    }
    this.todaySearch = "";
    this.showTodayModal = true;
    this.render();
  }

  closeTodayModal() {
    this.showTodayModal = false;
    this.render();
  }

  switchTodayTab(tab) {
    this.todayModalTab = tab;
    this.render();
  }

  toggleTodayHideMeaning() {
    this.todayHideMeaning = !this.todayHideMeaning;
    this.render();
  }

  setTodaySearch(val) {
    this.todaySearch = val || "";
    const listEl = document.getElementById("fc-today-list-body");
    if (listEl) {
      listEl.innerHTML = this.buildTodayListRowsHtml();
    }
  }

  buildTodayListRowsHtml() {
    const lists = this.getTodayLists(this.activeDeck);
    const items = this.todayModalTab === "studied" ? lists.studied : lists.upcoming;
    const kw = (this.todaySearch || "").trim().toLowerCase();

    const filtered = [];
    for (const it of items) {
      const card = this.getCardData(it.id);
      if (!card) continue;
      if (kw) {
        const hay = `${card.label} ${card.kanji} ${card.kana} ${card.meaning} ${card.example}`.toLowerCase();
        if (!hay.includes(kw)) continue;
      }
      filtered.push({ item: it, card });
    }

    if (filtered.length === 0) {
      const emptyMsg = kw
        ? "Không tìm thấy thẻ nào khớp từ khóa."
        : (this.todayModalTab === "studied"
            ? "Hôm nay chưa có thẻ nào đã học trong bộ này."
            : "🎉 Tuyệt vời! Không còn thẻ nào cần học hôm nay trong bộ này.");
      return `<div class="fc-today-empty">${emptyMsg}</div>`;
    }

    const hideCls = this.todayHideMeaning ? "fc-blur-secret" : "";
    return filtered.map(({ item, card }, idx) => {
      let tagText = "Đã học";
      let tagCls = "fc-tag-done";
      if (this.todayModalTab === "upcoming") {
        if (item.qType === "new") { tagText = "Mới"; tagCls = "fc-tag-new"; }
        else if (item.qType === "learn") { tagText = "Đang học"; tagCls = "fc-tag-learn"; }
        else { tagText = "Cần ôn"; tagCls = "fc-tag-rev"; }
      }
      const exHtml = card.example ? `<div class="fc-today-ex ${hideCls}"><span>${this.escapeHtml(card.example)}</span>${card.exampleMeaning ? `<div class="fc-today-ex-vi">${this.escapeHtml(card.exampleMeaning).replace(/\n/g, "<br>")}</div>` : ""}</div>` : "";
      return `
        <div class="fc-today-row">
          <div class="fc-today-row-top">
            <div class="fc-today-row-head">
              <span class="fc-today-idx">${idx + 1}.</span>
              <span class="fc-today-kanji">${this.escapeHtml(card.kanji)}</span>
              ${card.kana ? `<span class="fc-today-kana ${hideCls}">${this.escapeHtml(card.kana)}</span>` : ""}
              <span class="fc-today-tag ${tagCls}">${tagText}</span>
            </div>
            <div class="fc-today-row-audio">
              ${card.audio ? `<button class="fc-mini-audio" onclick="flashcardApp.playCardAudioById(${card.id}, 'word')" title="Nghe từ"><i class="fas fa-volume-up"></i></button>` : ""}
              ${card.exAudio ? `<button class="fc-mini-audio" onclick="flashcardApp.playCardAudioById(${card.id}, 'example')" title="Nghe ví dụ"><i class="fas fa-headphones"></i></button>` : ""}
            </div>
          </div>
          <div class="fc-today-meaning ${hideCls}">${this.escapeHtml(card.meaning)}</div>
          ${exHtml}
        </div>
      `;
    }).join("");
  }

  buildTodayModalHtml() {
    if (!this.showTodayModal) return "";
    const lists = this.getTodayLists(this.activeDeck);
    const deckName = this.activeDeck === "vocab" ? "Mimi Kara Oboeru (Từ vựng N2)" : "Ngữ Pháp Cốt Lõi (153 Mẫu)";
    return `
      <div class="fc-modal-backdrop" onclick="if(event.target===this) flashcardApp.closeTodayModal()">
        <div class="fc-modal-dialog">
          <div class="fc-modal-head">
            <div>
              <div class="fc-modal-title">📋 Danh sách hôm nay</div>
              <div class="fc-modal-sub">${deckName}</div>
            </div>
            <button class="fc-modal-close" onclick="flashcardApp.closeTodayModal()" title="Đóng">✕</button>
          </div>

          <div class="fc-modal-tabs">
            <button class="fc-modal-tab ${this.todayModalTab === "upcoming" ? "active" : ""}" onclick="flashcardApp.switchTodayTab('upcoming')">
              📌 Sẽ học / Còn lại (${lists.upcoming.length})
            </button>
            <button class="fc-modal-tab ${this.todayModalTab === "studied" ? "active" : ""}" onclick="flashcardApp.switchTodayTab('studied')">
              ✅ Đã học hôm nay (${lists.studied.length})
            </button>
          </div>

          <div class="fc-modal-controls">
            <input type="text" class="fc-modal-search" placeholder="🔍 Tìm nhanh Kanji, Kana, nghĩa..."
                   value="${this.escapeHtml(this.todaySearch)}"
                   oninput="flashcardApp.setTodaySearch(this.value)" />
            <button class="fc-tool-btn ${this.todayHideMeaning ? "active-fire" : ""}" onclick="flashcardApp.toggleTodayHideMeaning()" title="Ẩn/hiện nghĩa và cách đọc để tự kiểm tra nhanh">
              ${this.todayHideMeaning ? "👁 Hiện nghĩa" : "🙈 Ẩn nghĩa"}
            </button>
          </div>

          <div id="fc-today-list-body" class="fc-modal-list">
            ${this.buildTodayListRowsHtml()}
          </div>
        </div>
      </div>
    `;
  }

  toggleAutoPlay() {
    this.prefs.autoPlayAudio = !this.prefs.autoPlayAudio;
    this.savePrefs();
    this.render();
  }

  cycleTheme() {
    const order = ["matcha", "dark", "light"];
    const idx = order.indexOf(this.prefs.theme);
    this.prefs.theme = order[(idx + 1) % order.length];
    this.savePrefs();
    this.render();
  }

  bindKeyboard() {
    document.addEventListener("keydown", (e) => {
      // Chỉ bắt phím khi đang ở Tab Flashcard trên Dashboard và không đang nhập input
      const pane = document.getElementById("tab-content-flashcards");
      if (!pane || pane.style.display === "none") return;
      const dash = document.getElementById("view-dashboard");
      if (dash && dash.style.display === "none") return;
      if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA")) return;

      if (this.showTodayModal) {
        if (e.key === "Escape") {
          e.preventDefault();
          this.closeTodayModal();
        }
        return;
      }

      if (e.code === "Space" || e.code === "Enter") {
        if (!this.isFlipped && this.currentCardItem) {
          e.preventDefault();
          this.flipCard();
        }
      } else if (this.isFlipped && this.currentCardItem) {
        if (this.practiceMode) {
          if (e.key === "1") { e.preventDefault(); this.answerCard(1); }
          else if (e.key === "2" || e.key === "3") { e.preventDefault(); this.answerCard(3); }
        } else {
          if (e.key === "1") { e.preventDefault(); this.answerCard(1); }
          else if (e.key === "2") { e.preventDefault(); this.answerCard(2); }
          else if (e.key === "3") { e.preventDefault(); this.answerCard(3); }
          else if (e.key === "4") { e.preventDefault(); this.answerCard(4); }
        }
      }
      if (e.key === "r" || e.key === "R") {
        this.playCurrentAudio("word");
      } else if (e.key === "e" || e.key === "E") {
        this.playCurrentAudio("example");
      }
    });
  }

  // ------------------------------------------------------------------
  // Tiện ích định dạng & Render UI
  // ------------------------------------------------------------------
  escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  formatTime(ts) {
    if (!ts) return "--:--";
    const d = new Date(ts);
    const hh = String(d.getHours()).padStart(2, "0");
    const mm = String(d.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }

  getSyncSummaryText() {
    if (!this.isCloudConfigured()) {
      return "Chưa bật Đồng Bộ Cloud (nhấn nút Đồng Bộ Cloud phía trên để liên kết PC)";
    }
    const parts = [];
    if (this.isSyncing) {
      parts.push("⏳ Đang đồng bộ...");
    } else if (this.snapshot && this.snapshot.updatedAt) {
      parts.push(`☁ PC cập nhật lúc ${this.formatTime(this.snapshot.updatedAt)}`);
    } else {
      parts.push("☁ Chưa có dữ liệu từ Widget PC");
    }
    if (this.pendingOps.length > 0) {
      parts.push(`⏳ Chờ đẩy Anki: ${this.pendingOps.length} lượt`);
    } else if (this.snapshot) {
      parts.push("✅ Đã khớp Anki");
    }
    return parts.join(" · ");
  }

  renderStatusOnly() {
    const el = document.getElementById("fc-sync-status-text");
    if (el) el.textContent = this.getSyncSummaryText();
  }

  render() {
    const root = document.getElementById("flashcard-app-root");
    if (!root) return;

    const vocabCnt = this.getDeckCounts("vocab");
    const gramCnt = this.getDeckCounts("grammar");
    const snapDeck = this.snapshot && this.snapshot.decks ? this.snapshot.decks[this.activeDeck] : null;
    const stats = this.snapshot && this.snapshot.stats ? this.snapshot.stats : {};
    const hardCount = snapDeck && Array.isArray(snapDeck.hardCards) ? snapDeck.hardCards.length : 0;
    const todayLists = this.getTodayLists(this.activeDeck);
    const todayTotalList = todayLists.upcoming.length + todayLists.studied.length;

    const themeClass = `fc-theme-${this.prefs.theme || "matcha"}`;
    const themeLabel = this.prefs.theme === "matcha" ? "Matcha" : (this.prefs.theme === "dark" ? "Tối" : "Sáng");

    let cardHtml = "";
    if (!this.currentCardItem) {
      const doneTitle = this.practiceMode
        ? "🎉 Hoàn thành phiên ôn thẻ hay quên!"
        : "🎉 Tuyệt vời! Bạn đã học xong bộ này hôm nay!";
      const doneSub = this.practiceMode
        ? `Bạn đã nhớ lại ${this.practiceRemembered}/${this.practiceTotal} thẻ khó.`
        : (this.pendingOps.length > 0
            ? `Đã ghi nhận ${this.pendingOps.length} lượt ôn lên Cloud — sáng mai bật máy tính, Widget sẽ tự cập nhật vào Anki Desktop.`
            : "Hãy chuyển sang bộ thẻ còn lại hoặc bấm ↻ Đồng bộ để kiểm tra thẻ mới từ PC.");
      cardHtml = `
        <div class="fc-done-state">
          <div class="fc-done-title">${doneTitle}</div>
          <p class="fc-done-sub">${doneSub}</p>
          <div class="fc-done-actions">
            ${this.practiceMode
              ? `<button class="fc-btn-primary" onclick="flashcardApp.togglePracticeMode()">Quay lại học chính</button>`
              : `<button class="fc-btn-primary" onclick="flashcardApp.selectDeck('${this.activeDeck === "vocab" ? "grammar" : "vocab"}')">Chuyển sang ${this.activeDeck === "vocab" ? "Ngữ Pháp Cốt Lõi" : "Mimi Kara Oboeru"}</button>`
            }
            ${!this.practiceMode && hardCount > 0
              ? `<button class="fc-btn-ghost" onclick="flashcardApp.togglePracticeMode()">🔥 Ôn ${hardCount} thẻ hay quên</button>`
              : ""
            }
          </div>
        </div>
      `;
    } else {
      const card = this.getCardData(this.currentCardItem.id);
      if (!card) {
        cardHtml = `<div class="fc-done-state"><p>Không tìm thấy nội dung thẻ #${this.currentCardItem.id}.</p></div>`;
      } else {
        const deckLabel = this.activeDeck === "vocab" ? "Mimi Kara Oboeru" : "Ngữ Pháp Cốt Lõi";
        const badgeText = this.practiceMode
          ? `🔥 Ôn thẻ khó (${this.practiceRemembered}/${this.practiceTotal})`
          : `${this.escapeHtml(card.label || ("#" + card.id))} · ${deckLabel}`;
        const hasWordAudio = !!card.audio;
        const hasExAudio = !!card.exAudio;
        const ivs = this.currentCardItem.intervals || ["10ph", "1ng", "4ng", "7ng"];

        const exMeaningHtml = this.escapeHtml(card.exampleMeaning).replace(/\n/g, "<br>");
        const exampleHtml = this.escapeHtml(card.example).replace(/\n/g, "<br>");

        let actionsHtml = "";
        if (!this.isFlipped) {
          actionsHtml = `
            <button class="fc-reveal-btn" onclick="flashcardApp.flipCard()">
              Hiện đáp án <span class="fc-kbd">Space</span>
            </button>
          `;
        } else if (this.practiceMode) {
          actionsHtml = `
            <div class="fc-practice-btns">
              <button class="fc-rate-btn fc-rate-again" onclick="flashcardApp.answerCard(1)">
                <span class="fc-rate-label">Quên (Ôn lại)</span>
                <span class="fc-rate-sub">Phím 1</span>
              </button>
              <button class="fc-rate-btn fc-rate-good" onclick="flashcardApp.answerCard(3)">
                <span class="fc-rate-label">Đã nhớ</span>
                <span class="fc-rate-sub">Phím 2</span>
              </button>
            </div>
          `;
        } else {
          actionsHtml = `
            <div class="fc-rate-grid">
              <button class="fc-rate-btn fc-rate-again" onclick="flashcardApp.answerCard(1)">
                <span class="fc-rate-label">Lại</span>
                <span class="fc-rate-sub">${this.escapeHtml(ivs[0] || "<10ph")}</span>
              </button>
              <button class="fc-rate-btn fc-rate-hard" onclick="flashcardApp.answerCard(2)">
                <span class="fc-rate-label">Khó</span>
                <span class="fc-rate-sub">${this.escapeHtml(ivs[1] || "1ng")}</span>
              </button>
              <button class="fc-rate-btn fc-rate-good" onclick="flashcardApp.answerCard(3)">
                <span class="fc-rate-label">Tốt</span>
                <span class="fc-rate-sub">${this.escapeHtml(ivs[2] || "3ng")}</span>
              </button>
              <button class="fc-rate-btn fc-rate-easy" onclick="flashcardApp.answerCard(4)">
                <span class="fc-rate-label">Dễ</span>
                <span class="fc-rate-sub">${this.escapeHtml(ivs[3] || "6ng")}</span>
              </button>
            </div>
          `;
        }

        cardHtml = `
          <div class="fc-card-header">
            <span class="fc-card-meta">${badgeText}</span>
            <div class="fc-audio-btns">
              ${hasWordAudio ? `<button class="fc-audio-btn" onclick="event.stopPropagation(); flashcardApp.playCurrentAudio('word')" title="Nghe phát âm từ (R)"><i class="fas fa-volume-up"></i> Từ</button>` : ""}
              ${hasExAudio ? `<button class="fc-audio-btn" onclick="event.stopPropagation(); flashcardApp.playCurrentAudio('example')" title="Nghe câu ví dụ (E)"><i class="fas fa-headphones"></i> VD</button>` : ""}
            </div>
          </div>

          <div class="fc-card-body ${!this.isFlipped ? "fc-tappable" : ""}" onclick="${!this.isFlipped ? "flashcardApp.flipCard()" : ""}">
            <div class="fc-kanji">${this.escapeHtml(card.kanji)}</div>
            ${!this.isFlipped
              ? `<div class="fc-tap-hint">Chạm vào thẻ hoặc nhấn Space để lật đáp án</div>`
              : `
                <div class="fc-kana">${this.escapeHtml(card.kana)}</div>
                <div class="fc-meaning">${this.escapeHtml(card.meaning)}</div>
                ${card.example ? `
                  <div class="fc-example-box">
                    <div class="fc-ex-jp">${exampleHtml}</div>
                    ${card.exampleMeaning ? `<div class="fc-ex-vi">${exMeaningHtml}</div>` : ""}
                  </div>
                ` : ""}
              `
            }
          </div>

          <div class="fc-card-footer">
            ${actionsHtml}
          </div>
        `;
      }
    }

    // Thống kê dưới chân thẻ
    const studied = snapDeck ? snapDeck.studied : 0;
    const total = snapDeck ? snapDeck.total : (this.activeDeck === "vocab" ? 1061 : 153);
    const mature = snapDeck ? snapDeck.mature : 0;
    const pct = total > 0 ? ((studied / total) * 100).toFixed(1) : "0.0";
    const streak = stats.streak || 0;
    const revToday = (stats.reviewedToday || 0) + this.pendingOps.length;

    root.innerHTML = `
      <div class="fc-shell ${themeClass}">
        <!-- Hàng chọn bộ thẻ -->
        <div class="fc-deck-bar">
          <button class="fc-deck-pill ${this.activeDeck === "vocab" && !this.practiceMode ? "active" : ""}" onclick="flashcardApp.selectDeck('vocab')">
            <span class="fc-deck-title">📘 Mimi Kara Oboeru</span>
            <span class="fc-counts">
              <span class="fc-c-new" title="Thẻ mới">${vocabCnt.newCount}</span>·<span class="fc-c-learn" title="Đang học">${vocabCnt.learnCount}</span>·<span class="fc-c-rev" title="Cần ôn">${vocabCnt.reviewCount}</span>
            </span>
          </button>
          <button class="fc-deck-pill ${this.activeDeck === "grammar" && !this.practiceMode ? "active" : ""}" onclick="flashcardApp.selectDeck('grammar')">
            <span class="fc-deck-title">📙 Ngữ Pháp Cốt Lõi</span>
            <span class="fc-counts">
              <span class="fc-c-new" title="Thẻ mới">${gramCnt.newCount}</span>·<span class="fc-c-learn" title="Đang học">${gramCnt.learnCount}</span>·<span class="fc-c-rev" title="Cần ôn">${gramCnt.reviewCount}</span>
            </span>
          </button>
        </div>

        <!-- Thanh công cụ phụ & trạng thái đồng bộ -->
        <div class="fc-toolbar">
          <div class="fc-toolbar-left">
            <button class="fc-tool-btn fc-today-btn" onclick="flashcardApp.openTodayModal()" title="Xem trước các thẻ sẽ học và xem lại các thẻ đã học hôm nay">
              📋 Hôm nay (${todayLists.upcoming.length} chờ · ${todayLists.studied.length} xong)
            </button>
            <button class="fc-tool-btn ${this.practiceMode ? "active-fire" : ""}" onclick="flashcardApp.togglePracticeMode()" title="Luyện riêng các thẻ hay quên từ Anki">
              🔥 Thẻ hay quên${hardCount > 0 ? ` (${hardCount})` : ""}
            </button>
            <button class="fc-tool-btn" onclick="flashcardApp.toggleAutoPlay()" title="Tự động phát âm khi hiện thẻ">
              ${this.prefs.autoPlayAudio ? "🔊 Tự phát: BẬT" : "🔇 Tự phát: TẮT"}
            </button>
            <button class="fc-tool-btn" onclick="flashcardApp.cycleTheme()" title="Đổi giao diện màu thẻ">
              🎨 ${themeLabel}
            </button>
          </div>
          <div class="fc-toolbar-right">
            <span id="fc-sync-status-text" class="fc-sync-text">${this.escapeHtml(this.getSyncSummaryText())}</span>
            <button class="fc-tool-btn fc-sync-btn" onclick="flashcardApp.syncWithCloud(false)" title="Đồng bộ ngay với Widget PC / Anki qua Firebase">
              <i class="fas fa-sync-alt ${this.isSyncing ? "fa-spin" : ""}"></i> Đồng bộ
            </button>
          </div>
        </div>

        <!-- Thẻ Flashcard chính -->
        <div class="fc-card-stage">
          ${cardHtml}
        </div>

        <!-- Thanh thống kê gọn -->
        <div class="fc-stats-strip">
          <span>🔥 Streak: <b>${streak} ngày</b></span>
          <span>✅ Hôm nay: <b>${revToday} lượt</b></span>
          <span>📊 Đã học: <b>${studied}/${total} (${pct}%)</b></span>
          <span>🌟 Thành thạo: <b>${mature}</b></span>
        </div>

        ${this.buildTodayModalHtml()}
      </div>
    `;
  }
}

window.JLPTFlashcardModule = JLPTFlashcardModule;
