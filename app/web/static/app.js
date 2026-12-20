/* Progressive enhancement for read/save and batch cleanup actions: update in
   place without losing scroll position. Without JS the forms still POST and
   redirect, so every action keeps a server-rendered fallback. */
(() => {
  const toast = document.getElementById("toast");
  let toastTimer = null;
  let refreshBatchBar = null;

  function showToast(message) {
    if (!toast) return;
    toast.textContent = message;
    toast.hidden = false;
    toast.classList.remove("toast-show");
    // restart entry animation
    void toast.offsetWidth;
    toast.classList.add("toast-show");
    if (toastTimer) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      toast.classList.remove("toast-show");
      toast.hidden = true;
    }, 2200);
  }

  function libraryInfo(form) {
    const action = form.getAttribute("action") || "";
    const match = action.match(/^\/papers\/(\d+)\/(read|save)$/);
    if (!match) return null;
    return { paperId: Number(match[1]), action: match[2] };
  }

  function buttonFor(form) {
    return form.querySelector('button[type="submit"]');
  }

  function syncCard(card, data) {
    const read = Boolean(data.read);
    const saved = Boolean(data.saved);
    card.classList.toggle("is-read", read);
    card.querySelectorAll('[data-role="read-badge"]').forEach((el) => { el.hidden = !read; });
    card.querySelectorAll('[data-role="saved-badge"]').forEach((el) => { el.hidden = !saved; });
    card.querySelectorAll("form").forEach((form) => {
      const info = libraryInfo(form);
      if (!info) return;
      form.dataset.busy = "";
      const button = buttonFor(form);
      if (button) {
        button.disabled = false;
        button.classList.toggle("is-on", info.action === "read" ? read : saved);
        button.setAttribute("aria-pressed", info.action === "read" ? String(read) : String(saved));
      }
      if (info.action === "read") {
        const input = form.querySelector('input[name="is_read"]');
        if (input) input.value = read ? "0" : "1";
        if (button) {
          button.textContent = read ? "标为未读" : "标为已读";
          button.title = read ? "标为未读" : "标为已读";
        }
      } else {
        const input = form.querySelector('input[name="is_saved"]');
        if (input) input.value = saved ? "0" : "1";
        if (button) {
          button.textContent = saved ? "★ 取消收藏" : "☆ 收藏";
          button.title = saved ? "取消收藏" : "收藏稍后读";
        }
      }
    });
  }

  function updateCounts(data) {
    const numeric = (key, selectors) => {
      if (typeof data[key] !== "number") return;
      document.querySelectorAll(selectors).forEach((el) => {
        el.textContent = String(data[key]);
      });
    };
    numeric("unread_count", '[data-count="unread"]');
    numeric("saved_count", '[data-count="saved"], [data-count="saved-total"]');
    numeric("saved_unread", '[data-count="saved-unread"]');
    numeric("saved_read", '[data-count="saved-read"]');
    numeric("queue_recommended", '[data-count="queue-recommended"]');
    numeric("queue_low", '[data-count="queue-low"]');
    if (typeof data.saved_read === "number" && typeof data.saved_count === "number") {
      const percent = data.saved_count > 0 ? Math.round((data.saved_read / data.saved_count) * 100) : 0;
      document.querySelectorAll("[data-saved-progress]").forEach((el) => {
        el.style.width = `${percent}%`;
      });
    }
  }

  function adjustTotal(delta) {
    document.querySelectorAll('[data-count="total"]').forEach((el) => {
      const next = Math.max(0, Number(el.textContent || "0") + delta);
      el.textContent = String(next);
    });
  }

  function adjustRecommendedQueue(delta) {
    if (document.body.dataset.queueRecent !== "true") return;
    document.querySelectorAll('[data-count="queue-recommended"]').forEach((el) => {
      const next = Math.max(0, Number(el.textContent || "0") + delta);
      el.textContent = String(next);
    });
  }

  function removeFromFilteredView(info, data) {
    const onSavedView = document.body.dataset.savedView === "true";
    const onUnreadView = document.body.dataset.unreadView === "true";
    const onReadView = document.body.dataset.readView === "true";
    const remove =
      (info.action === "save" && onSavedView && !data.saved) ||
      (info.action === "read" && onUnreadView && data.read) ||
      (info.action === "read" && onReadView && !data.read);
    if (!remove) return;
    const cards = Array.from(document.querySelectorAll(`.paper-card[data-paper-id="${info.paperId}"]`));
    cards.forEach((card) => {
      card.classList.add("is-leaving");
      window.setTimeout(() => {
        card.remove();
        if (typeof refreshBatchBar === "function") refreshBatchBar();
      }, 180);
    });
    adjustTotal(-1);
    window.setTimeout(() => {
      const list = document.querySelector(".paper-list");
      if (list && !list.querySelector(".paper-card")) window.location.reload();
    }, 280);
  }

  async function handleSubmit(event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const info = libraryInfo(form);
    if (!info) return;
    event.preventDefault();
    if (form.dataset.busy === "1") return;
    form.dataset.busy = "1";
    const buttons = Array.from(form.querySelectorAll('button[type="submit"]'));
    buttons.forEach((button) => { button.disabled = true; });
    try {
      const body = new URLSearchParams();
      new FormData(form).forEach((value, key) => body.append(key, String(value)));
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "X-Requested-With": "fetch" },
        body,
        credentials: "same-origin",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (!data.ok) throw new Error(data.error || "request failed");
      const card = document.querySelector(`.paper-card[data-paper-id="${info.paperId}"]`);
      const wasRead = card ? card.classList.contains("is-read") : null;
      const wasSaved = card ? Boolean(card.querySelector('[data-role="saved-badge"]:not([hidden])')) : null;
      document.querySelectorAll(`[data-paper-id="${info.paperId}"]`).forEach((node) => syncCard(node, data));
      updateCounts(data);
      if (info.action === "save") {
        showToast(data.saved ? "已收藏，可在「收藏夹」查看" : "已取消收藏");
      } else {
        showToast(data.read ? "已标为已读" : "已标为未读");
        if (wasRead !== null && wasRead !== Boolean(data.read)) {
          const homeView = document.body.dataset.homeView;
          if (homeView === "recommended" && Boolean(data.read)) adjustRecommendedQueue(-1);
          if (homeView === "recommended" && !data.read) adjustRecommendedQueue(1);
        }
      }
      if (info.action === "save" && wasSaved !== null && wasSaved !== Boolean(data.saved)) {
        // Counts in the global tab badges are refreshed from the server payload.
        if (data.saved && typeof data.saved_count === "number") updateCounts(data);
      }
      removeFromFilteredView(info, data);
    } catch (_error) {
      // Network/script failure: fall back to the server-rendered redirect flow.
      form.dataset.busy = "";
      buttons.forEach((button) => { button.disabled = false; });
      HTMLFormElement.prototype.submit.call(form);
    }
  }

  async function handleBatchSubmit(event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.id !== "batch-read-form") return;
    event.preventDefault();
    if (form.dataset.busy === "1") return;
    const checked = Array.from(document.querySelectorAll("input.batch-check:checked"));
    if (!checked.length) return;
    form.dataset.busy = "1";
    const buttons = Array.from(form.querySelectorAll('button[type="submit"]'));
    buttons.forEach((button) => { button.disabled = true; });
    try {
      const body = new URLSearchParams();
      checked.forEach((checkbox) => body.append("paper_ids", checkbox.value));
      body.append("is_read", "1");
      body.append("next_url", window.location.pathname + window.location.search);
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Accept": "application/json", "X-Requested-With": "fetch" },
        body,
        credentials: "same-origin",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (!data.ok) throw new Error(data.error || "request failed");
      const ids = new Set(checked.map((checkbox) => checkbox.value));
      checked.forEach((checkbox) => { checkbox.disabled = true; });
      document.querySelectorAll(".paper-card").forEach((card) => {
        if (!ids.has(card.dataset.paperId || "")) return;
        card.classList.add("is-leaving");
        window.setTimeout(() => {
          card.remove();
          if (typeof refreshBatchBar === "function") refreshBatchBar();
        }, 180);
      });
      const updated = Number(data.updated || 0);
      adjustTotal(-updated);
      updateCounts(data);
      showToast(updated > 0 ? `已将 ${updated} 篇标为已读并移出队列` : "没有可更新的论文");
      window.setTimeout(() => {
        if (!document.querySelector(".paper-card")) window.location.reload();
        else if (typeof refreshBatchBar === "function") refreshBatchBar();
      }, 260);
    } catch (_error) {
      form.dataset.busy = "";
      buttons.forEach((button) => { button.disabled = false; });
      HTMLFormElement.prototype.submit.call(form);
    }
  }

  function initBatch() {
    const form = document.getElementById("batch-read-form");
    if (!(form instanceof HTMLFormElement)) return;
    const checks = () => Array.from(document.querySelectorAll("input.batch-check"));
    const submit = form.querySelector("[data-batch-submit]");
    const toggle = form.querySelector("[data-batch-toggle]");
    const sync = () => {
      const all = checks();
      const selected = all.filter((checkbox) => checkbox.checked).length;
      document.querySelectorAll("[data-batch-count]").forEach((el) => { el.textContent = String(selected); });
      if (submit) submit.disabled = selected === 0;
      if (toggle) toggle.textContent = all.length > 0 && selected === all.length ? "取消全选" : "全选本页";
      form.dataset.busy = "";
      form.classList.toggle("has-selection", selected > 0);
    };
    refreshBatchBar = sync;
    document.addEventListener("change", (event) => {
      if (event.target instanceof HTMLInputElement && event.target.classList.contains("batch-check")) sync();
    });
    if (toggle) {
      toggle.addEventListener("click", () => {
        const all = checks();
        const shouldCheck = !all.every((checkbox) => checkbox.checked);
        all.forEach((checkbox) => { checkbox.checked = shouldCheck; });
        sync();
      });
    }
    form.addEventListener("submit", handleBatchSubmit);
    sync();
  }

  document.addEventListener("submit", handleSubmit);
  initBatch();
  window.RadarUI = { showToast, updateCounts };
})();
