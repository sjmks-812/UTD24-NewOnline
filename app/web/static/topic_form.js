/*
 * Topic form: live, read-only impact preview (F2).
 *
 * - Debounces input/change events (450 ms) and POSTs the form as FormData to
 *   /topics/preview with JSON headers.
 * - Only updates preview DOM text; never submits the form and never enqueues AI.
 * - Stale responses are dropped via a sequence number + AbortController.
 * - Preview failures never block saving; the form still posts to the normal
 *   create/update endpoint which rebuilds keyword matches server-side.
 * - Without JavaScript the "预览影响" button falls back to a full-page POST to
 *   /topics/preview (server-rendered form), and both save buttons still work.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-tpf-form]");
  if (!form) {
    return;
  }

  var previewUrl = form.getAttribute("data-preview-url") || "/topics/preview";
  var card = form.querySelector("[data-tpf-preview]");
  var aiConfigured = form.getAttribute("data-ai-configured") === "true";
  var root = card || form;

  var els = {
    matched: root.querySelector("[data-tpf-matched]"),
    pending: root.querySelector("[data-tpf-pending]"),
    cost: root.querySelector("[data-tpf-cost]"),
    remaining: root.querySelector("[data-tpf-remaining]"),
    note: root.querySelector("[data-tpf-note]"),
    warnings: root.querySelector("[data-tpf-warnings]"),
    status: root.querySelector("[data-tpf-status]"),
    evalPack: form.querySelector("[data-tpf-eval-pack]"),
    evalBtn: form.querySelector("[data-tpf-save-eval]"),
    evalHint: form.querySelector("[data-tpf-eval-hint]"),
    previewBtn: form.querySelector("[data-tpf-preview-btn]")
  };

  var DEBOUNCE_MS = 450;
  var MSG_NETWORK_FAIL = "暂时无法预览，保存前仍会按规则初筛；请检查网络后重试。";
  var MSG_NOT_CONFIGURED_HINT = "尚未配置模型 API Key：只能“仅保存规则”，不会产生 AI 费用；配置 Key 后才可选择“保存并评估”。";
  var MSG_IDLE_HINT = "“仅保存规则”不会调用 AI；填好必填项并预览后，若有待评估论文可选择“保存并评估”。";
  var MSG_NO_PENDING_HINT = "按当前规则保存后没有需要新评估的论文，无需调用 AI；只需点击“仅保存规则”。";

  var seq = 0;
  var controller = null;
  var timer = null;
  var lastPreview = null;

  function toNumber(value) {
    var n = Number(value);
    return Number.isFinite(n) ? n : null;
  }

  function formatCost(value) {
    var n = toNumber(value);
    return n === null ? "—" : "¥" + n.toFixed(4);
  }

  function formatBudget(value) {
    var n = toNumber(value);
    return n === null ? "—" : "¥" + n.toFixed(2);
  }

  function setStatus(text, tone) {
    if (!els.status) {
      return;
    }
    els.status.textContent = text || "";
    if (tone) {
      els.status.setAttribute("data-tone", tone);
    } else {
      els.status.removeAttribute("data-tone");
    }
  }

  function setCardState(state) {
    if (card) {
      card.classList.toggle("is-loading", state === "loading");
      card.classList.toggle("is-error", state === "error");
      card.classList.toggle("is-ready", state === "ready");
      card.setAttribute("aria-busy", state === "loading" ? "true" : "false");
    }
    if (state === "loading") {
      setStatus("正在按当前输入估算影响…", "loading");
    }
  }

  function renderWarnings(warnings) {
    if (!els.warnings) {
      return;
    }
    var list = Array.isArray(warnings) ? warnings : [];
    els.warnings.textContent = "";
    list.forEach(function (warning) {
      var li = document.createElement("li");
      li.textContent = String(warning);
      els.warnings.appendChild(li);
    });
    els.warnings.hidden = list.length === 0;
  }

  /*
   * The explicit "保存并评估" action is only offered when AI is configured AND
   * the latest preview has something to evaluate.  The caption next to the
   * button states that it calls paid AI and uses the preview estimate.
   */
  function updateEvalAffordance(preview) {
    var pending = preview ? toNumber(preview.newly_pending) : null;
    var ready = Boolean(aiConfigured && preview && pending !== null && pending > 0);

    if (els.evalPack) {
      els.evalPack.hidden = !ready;
    }
    if (els.evalBtn) {
      els.evalBtn.disabled = !ready;
      els.evalBtn.textContent = ready
        ? "保存并评估（约 " + formatCost(preview.estimated_cost_cny) + "）"
        : "保存并评估";
    }
    if (!els.evalHint) {
      return;
    }
    if (!aiConfigured) {
      els.evalHint.textContent = MSG_NOT_CONFIGURED_HINT;
    } else if (!preview) {
      els.evalHint.textContent = MSG_IDLE_HINT;
    } else if (pending !== null && pending > 0) {
      els.evalHint.textContent =
        "“保存并评估”将调用付费 AI，按预览费用估算（预计待评估 " + pending + " 篇，上限约 " +
        formatCost(preview.estimated_cost_cny) + "）；实际按 token 计费。仅点击“仅保存规则”不会调用 AI。";
    } else {
      els.evalHint.textContent = MSG_NO_PENDING_HINT;
    }
  }

  function renderPreview(data) {
    lastPreview = data;
    if (els.matched) {
      els.matched.textContent = String(data.matched);
    }
    if (els.pending) {
      els.pending.textContent = String(data.newly_pending);
    }
    if (els.cost) {
      els.cost.textContent = formatCost(data.estimated_cost_cny);
    }
    if (els.remaining) {
      els.remaining.textContent = formatBudget(data.remaining_budget_cny);
    }
    if (els.note) {
      els.note.textContent = data.estimate_note || "";
    }
    renderWarnings(data.warnings);
    updateEvalAffordance(data);
  }

  /*
   * On failure or invalid input, keep the last usable numbers (or the initial
   * dashes) and say clearly that preview is unavailable.  Saving is never blocked.
   */
  function renderFailure(message) {
    setCardState("error");
    setStatus(message, "error");
    updateEvalAffordance(lastPreview);
  }

  function requestPreview() {
    var mySeq = ++seq;
    if (controller) {
      try {
        controller.abort();
      } catch (err) {
        /* ignore abort errors */
      }
    }
    controller = typeof AbortController !== "undefined" ? new AbortController() : null;

    setCardState("loading");

    var body;
    try {
      body = new FormData(form);
    } catch (err) {
      renderFailure(MSG_NETWORK_FAIL);
      return;
    }

    var options = {
      method: "POST",
      headers: {
        "Accept": "application/json",
        "X-Requested-With": "fetch"
      },
      body: body,
      credentials: "same-origin"
    };
    if (controller) {
      options.signal = controller.signal;
    }

    fetch(previewUrl, options)
      .then(function (response) {
        return response.text().then(function (text) {
          var payload = null;
          try {
            payload = JSON.parse(text);
          } catch (err) {
            payload = null;
          }
          return { response: response, payload: payload };
        });
      })
      .then(function (result) {
        if (mySeq !== seq) {
          return; // a newer request superseded this one
        }
        var response = result.response;
        var data = result.payload;
        if (!response.ok || !data || data.ok !== true) {
          var reason = data && data.error ? String(data.error) : "请检查必填项是否填写完整";
          renderFailure("暂时无法预览：" + reason + "。修正后会自动重新估算，保存前仍会按规则初筛。");
          return;
        }
        renderPreview(data);
        setCardState("ready");
        setStatus("预览已按当前输入更新（未保存、未调用 AI）。", "ok");
      })
      .catch(function (error) {
        if (mySeq !== seq) {
          return;
        }
        if (error && error.name === "AbortError") {
          return;
        }
        renderFailure(MSG_NETWORK_FAIL);
      });
  }

  function schedulePreview() {
    if (timer) {
      clearTimeout(timer);
    }
    timer = setTimeout(function () {
      timer = null;
      requestPreview();
    }, DEBOUNCE_MS);
  }

  // Typing/selecting updates the preview after a short pause; nothing is submitted.
  form.addEventListener("input", schedulePreview);
  form.addEventListener("change", schedulePreview);

  // With JS, the "预览影响" button fetches a preview instead of navigating.
  // Save buttons are deliberately NOT intercepted: saving must never wait on or
  // be blocked by the preview, and only the evaluate button carries evaluate=1.
  form.addEventListener("submit", function (event) {
    var submitter = event.submitter || null;
    if (submitter && submitter.matches && submitter.matches("[data-tpf-preview-btn]")) {
      event.preventDefault();
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      requestPreview();
    }
  });

  // Back/forward cache restore: refresh the preview for the restored inputs.
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      schedulePreview();
    }
  });
})();
