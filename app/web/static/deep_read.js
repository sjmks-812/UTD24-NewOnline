/* 建模速读：原地生成 / 轮询进度 / 失败重试（无依赖，defer 加载）。
 *
 * 设计要点：
 *  - 渐进增强：表单仍是原生 POST（无 JS 时后端 303 回详情页）；JS 只拦截 [data-deep-form]，
 *    用 fetch 提交并原地更新，不 window.location.reload()，因此滚动位置自然保留。
 *  - 状态来源：GET {data-status-url} 返回 {ok, state, job_id, attempts, max_attempts, error, last_error, html?}。
 *    queued/running 继续轮询；done 用服务端可信 html 片段替换 #deep-read-panel；failed 就地显示原因并恢复重试按钮。
 *  - 安全：服务端 error / message 一律用 textContent 写入；只有 done 的 html（服务端模板片段）才允许 innerHTML。
 *  - 轮询：约 1.5s 一次；连续失败按 1.5s → 3s → 5s → 10s 退避（封顶 10s）；页面隐藏暂停，恢复可见立即检查；
 *    最长约 15 分钟后停止并提示刷新，避免永久轮询。
 *  - 404 语义：JSON {error:"paper_not_found"} 视为不可恢复失败并停止；其它 404/5xx/非 JSON/网络超时
 *    视为“暂时无法获取进度”，提示后继续有上限的退避轮询。
 */
(function () {
  "use strict";

  var POLL_INTERVAL_MS = 1500;
  var BACKOFF_MS = [1500, 3000, 5000, 10000];
  var MAX_POLL_MS = 15 * 60 * 1000;
  var STATUS_TIMEOUT_MS = 15000;
  var SUBMIT_TIMEOUT_MS = 30000;
  var RELOAD_GUARD_MS = 20000;

  var MSG = {
    submitting: "正在提交生成请求…",
    running: "正在生成建模速读…",
    loading: "正在加载生成结果…",
    done: "已生成并保存",
    failed: "生成失败，可重试",
    nokey: "尚未配置模型 API Key，请先到设置填写后再生成。",
    retry: "暂时无法获取进度，稍后会自动重试…",
    timeout: "生成耗时较长，已暂停自动刷新，请稍后刷新本页查看结果。",
    idleAfterPoll: "尚未开始生成，可点击按钮重试。",
    paperGone: "论文不存在或已被删除，无法获取生成进度。",
    noHtml: "已生成，但结果未能加载，请刷新本页查看。",
    noStatusUrl: "暂时无法获取生成进度，请稍后刷新本页查看。",
    submitFailed: "生成请求失败，请稍后重试。"
  };

  function init() {
    var root = document.querySelector("[data-deep-read]");
    if (!root) return;
    var panel = root.querySelector("#deep-read-panel") || root.querySelector("[data-deep-panel]");
    if (!panel) return;

    var statusUrl = root.getAttribute("data-status-url") || "";
    var paperId = root.getAttribute("data-paper-id") || "";
    var legacyStatus = root.getAttribute("data-legacy-status") || "";
    var state = root.getAttribute("data-state") || "idle";
    var hasResult = root.getAttribute("data-has-result") === "true" || !!panel.querySelector(".deep-grid");
    var notice = document.querySelector("[data-deep-notice]");

    // 已有服务端渲染结果时一律视为 done（即使旧上下文没给 deep_state）。
    if (hasResult) state = "done";

    var submitting = false;
    var stopped = true; // true = 当前没有轮询任务
    var pollTimer = null;
    var inFlight = false;
    var pendingImmediate = false;
    var failureCount = 0;
    var pollStartedAt = 0;

    // ------------------------------------------------------------ DOM helpers
    function qs(selector) {
      return root.querySelector(selector);
    }

    function setState(next) {
      state = next;
      root.setAttribute("data-state", next);
    }

    function setStatus(text) {
      var el = qs("[data-deep-status]");
      if (el) el.textContent = text || "";
    }

    function setSpinner(visible) {
      var el = qs("[data-deep-spinner]");
      if (el) el.hidden = !visible;
    }

    function setRefreshLink(visible) {
      var el = qs("[data-deep-refresh-link]");
      if (el) el.hidden = !visible;
    }

    function setBusyAttr(visible) {
      if (visible) root.setAttribute("aria-busy", "true");
      else root.removeAttribute("aria-busy");
    }

    function setCtaMode(mode) {
      var cta = qs("[data-deep-cta]");
      if (!cta) return;
      cta.classList.toggle("is-busy", mode === "busy");
      cta.classList.toggle("is-error", mode === "error");
      cta.classList.toggle("is-idle", mode === "idle");
    }

    function setButton(text, disabled) {
      var btn = qs("[data-deep-submit]");
      if (!btn) return;
      btn.disabled = !!disabled;
      if (text) btn.textContent = text;
    }

    function setHeading(text) {
      var heading = qs("[data-deep-cta] h3");
      if (heading) heading.textContent = text;
    }

    function revealBadges() {
      // 结果片段自带 [data-deep-badge]；注入后显式确保可见。
      var badges = root.querySelectorAll("[data-deep-badge]");
      for (var i = 0; i < badges.length; i += 1) badges[i].hidden = false;
    }

    function hideNotice() {
      if (notice) notice.hidden = true;
    }

    function notifySuccess(text) {
      // 可选增强：app.js 暴露的轻量 toast（window.RadarUI.showToast）；不可用时仅用状态区提示。
      try {
        if (window.RadarUI && typeof window.RadarUI.showToast === "function") {
          window.RadarUI.showToast(text);
          return true;
        }
      } catch (_error) {
        /* 不依赖 app.js：toast 失败不影响结果渲染 */
      }
      return false;
    }

    function hideError() {
      var box = qs("[data-deep-error]");
      var text = qs("[data-deep-error-text]");
      var link = qs("[data-deep-error-settings]");
      if (text) text.textContent = "";
      if (link) link.hidden = true;
      if (box) box.hidden = true;
    }

    function showError(message, showSettings) {
      var box = qs("[data-deep-error]");
      var text = qs("[data-deep-error-text]");
      var link = qs("[data-deep-error-settings]");
      if (!box) return;
      if (text) text.textContent = message || MSG.failed; // 服务端原因只作为纯文本，绝不作为 HTML
      if (link) link.hidden = !showSettings;
      box.hidden = false;
    }

    function looksLikeNokey(message) {
      var m = String(message || "").toLowerCase();
      return m.indexOf("api key") !== -1 || m.indexOf("nokey") !== -1 || m.indexOf("密钥") !== -1;
    }

    function cleanDeepParam() {
      // 去掉旧版 ?deep=queued / nokey 等参数，保留其它查询参数，不重载页面。
      try {
        if (!window.history || !window.history.replaceState || !window.URL) return;
        var url = new window.URL(window.location.href);
        if (url.searchParams.has("deep")) {
          url.searchParams.delete("deep");
          window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
        }
      } catch (_error) {
        /* history 不可用时忽略：仅影响地址栏整洁 */
      }
    }

    // ------------------------------------------------------ reload guard (兜底)
    function guardKey() {
      return "deep-read-reload:" + (paperId || "paper");
    }

    function canReload() {
      try {
        var now = Date.now();
        var last = Number(window.sessionStorage.getItem(guardKey()) || "0");
        if (last && now - last < RELOAD_GUARD_MS) return false;
        window.sessionStorage.setItem(guardKey(), String(now));
        return true;
      } catch (_error) {
        return true;
      }
    }

    function clearReloadGuard() {
      try {
        window.sessionStorage.removeItem(guardKey());
      } catch (_error) {
        /* ignore */
      }
    }

    // --------------------------------------------------------------- fetch JSON
    // 统一返回 {response, data, networkError}；网络错误/超时/非 JSON 不会抛到外层。
    function requestJson(url, options, timeoutMs) {
      var opts = options || {};
      var controller = null;
      var timer = null;
      if (typeof AbortController !== "undefined") {
        controller = new AbortController();
        opts.signal = controller.signal;
        timer = window.setTimeout(function () {
          try {
            controller.abort();
          } catch (_error) {
            /* ignore */
          }
        }, timeoutMs || STATUS_TIMEOUT_MS);
      }
      return window
        .fetch(url, opts)
        .then(function (response) {
          return response.text().then(function (text) {
            var data = null;
            if (text) {
              try {
                data = JSON.parse(text);
              } catch (_error) {
                data = null;
              }
            }
            return { response: response, data: data, networkError: null };
          });
        })
        .catch(function (error) {
          return { response: null, data: null, networkError: error || true };
        })
        .then(function (result) {
          if (timer) window.clearTimeout(timer);
          return result;
        });
    }

    // ------------------------------------------------------------- UI: busy/retry
    function attemptsOf(data) {
      var n = Number(data && data.attempts);
      return isFinite(n) && n > 0 ? n : 0;
    }

    function applyBusyState(nextState, data) {
      setState(nextState);
      setBusyAttr(true);
      hideNotice();
      hideError();
      setCtaMode("busy");
      setButton(MSG.running, true);
      setSpinner(true);
      setRefreshLink(true);
      var attempts = attemptsOf(data);
      var text;
      if (nextState === "running") {
        text = "正在生成建模速读…";
        if (attempts > 0) text += "（第 " + attempts + " 次尝试）";
      } else if (data && data.last_error && attempts > 0) {
        // 后端自动重试：job 回到 queued 且保留上次错误。
        text = "上次尝试失败，正在重试…（排队中）";
      } else {
        text = "已加入队列，排队中…";
        if (attempts > 0) text += "（第 " + attempts + " 次尝试）";
      }
      setStatus(text);
    }

    function restoreRetryUi() {
      // 仅当 CTA（form/按钮）仍在 DOM 中时调用（done 之前一直存在）。
      setBusyAttr(false);
      setSpinner(false);
      setRefreshLink(false);
      setCtaMode("error");
      if (qs("[data-deep-submit]")) {
        setButton("重新生成建模速读", false);
        setHeading("重新生成建模速读");
      }
    }

    // ------------------------------------------------------------- terminal states
    function applyDone(data) {
      stopPolling();
      hideNotice();
      hideError();
      setBusyAttr(false);
      setSpinner(false);
      setRefreshLink(false);
      var html = data && typeof data.html === "string" ? data.html : "";
      if (html) {
        // done 的 html 是服务端模板渲染的可信片段；原地替换，不重载页面，滚动位置保持。
        panel.innerHTML = html;
        setState("done");
        root.setAttribute("data-has-result", "true");
        revealBadges();
        clearReloadGuard();
        setStatus(MSG.done);
        notifySuccess("建模速读已生成并保存");
        cleanDeepParam();
        return true;
      }
      // 兜底：状态 done 但没有带 html —— 先尝试重载一次（带防循环保护）。
      setState("done");
      if (canReload()) {
        setStatus(MSG.loading);
        window.location.reload();
        return false;
      }
      setStatus(MSG.noHtml);
      setRefreshLink(true);
      return false;
    }

    function applyFailed(data) {
      stopPolling();
      hideNotice();
      setState("failed");
      clearReloadGuard();
      var reason = "";
      if (data && typeof data.error === "string") reason = data.error.trim();
      if (!reason) reason = "生成失败，可重试";
      if (qs("[data-deep-cta]")) {
        restoreRetryUi();
        setStatus(MSG.failed);
        showError(reason, looksLikeNokey(reason));
      } else {
        // 理论上不会出现（done 之后不会再轮询）；退化为反馈区提示。
        setStatus(MSG.failed);
        showError(reason, looksLikeNokey(reason));
        setRefreshLink(true);
      }
      cleanDeepParam();
    }

    function applyIdle() {
      stopPolling();
      setState("idle");
      setBusyAttr(false);
      hideNotice();
      hideError();
      clearReloadGuard();
      setSpinner(false);
      setRefreshLink(false);
      if (qs("[data-deep-cta]")) {
        setCtaMode("idle");
        if (qs("[data-deep-submit]")) {
          setButton("生成建模速读", false);
          setHeading("按需生成建模速读");
          setStatus(MSG.idleAfterPoll);
        } else {
          setStatus("尚未开始生成，请先配置 API Key 后重试。");
        }
      } else {
        setStatus("");
      }
      cleanDeepParam();
    }

    function handlePaperGone() {
      // 404 + {error:"paper_not_found"}：不可恢复，停止轮询并说明原因。
      stopPolling();
      hideNotice();
      setState("failed");
      clearReloadGuard();
      restoreRetryUi();
      setStatus(MSG.failed);
      showError(MSG.paperGone, false);
      cleanDeepParam();
    }

    // ------------------------------------------------------------------- polling
    function stopPolling() {
      stopped = true;
      pendingImmediate = false;
      if (pollTimer) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
    }

    function scheduleNext(delay) {
      if (stopped) return;
      if (pollTimer) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
      if (document.hidden) return; // 页面隐藏：暂停；恢复可见时由 visibilitychange 立即检查
      pollTimer = window.setTimeout(function () {
        pollTimer = null;
        poll();
      }, Math.max(0, delay || 0));
    }

    function startPolling() {
      stopped = false;
      failureCount = 0;
      pendingImmediate = false;
      if (!statusUrl) {
        stopPolling();
        setSpinner(false);
        setRefreshLink(true);
        setStatus(MSG.noStatusUrl);
        return;
      }
      if (pollStartedAt === 0) pollStartedAt = Date.now();
      scheduleNext(0); // 立即检查一次，之后按 POLL_INTERVAL_MS 轮询
    }

    function handlePollFailure(message) {
      failureCount += 1;
      var delay = BACKOFF_MS[Math.min(failureCount - 1, BACKOFF_MS.length - 1)];
      setStatus(message || MSG.retry);
      setSpinner(true);
      setRefreshLink(true);
      scheduleNext(delay);
    }

    function applyStatus(data) {
      var s = String((data && (data.state || data.status)) || "").trim();
      if (s === "done") {
        applyDone(data);
      } else if (s === "failed") {
        applyFailed(data);
      } else if (s === "queued" || s === "running") {
        applyBusyState(s, data);
        scheduleNext(POLL_INTERVAL_MS);
      } else if (s === "idle") {
        applyIdle();
      } else {
        // 未知状态：当作暂时失败，继续有上限的轮询。
        handlePollFailure(MSG.retry);
      }
    }

    function poll() {
      if (stopped) return;
      if (document.hidden) return; // 暂停中；恢复可见时立即检查
      if (inFlight) {
        pendingImmediate = true;
        return;
      }
      if (Date.now() - pollStartedAt > MAX_POLL_MS) {
        // 有上限轮询：15 分钟后停止，提示刷新（不永久轮询）。
        stopPolling();
        setBusyAttr(false);
        setSpinner(false);
        setRefreshLink(true);
        setStatus(MSG.timeout);
        return;
      }
      inFlight = true;
      pendingImmediate = false;
      requestJson(
        statusUrl,
        {
          method: "GET",
          credentials: "same-origin",
          cache: "no-store",
          headers: { Accept: "application/json", "X-Requested-With": "fetch" }
        },
        STATUS_TIMEOUT_MS
      )
        .then(function (result) {
          if (stopped) return;
          var response = result.response;
          var data = result.data;
          if (result.networkError || !response) {
            handlePollFailure(MSG.retry);
            return;
          }
          if (response.status === 404) {
            if (data && data.error === "paper_not_found") handlePaperGone();
            else handlePollFailure(MSG.retry);
            return;
          }
          if (!response.ok || !data || data.ok === false) {
            // 5xx / 非 JSON / 显式 ok:false：不当作任务失败，提示后继续退避轮询。
            handlePollFailure(MSG.retry);
            return;
          }
          failureCount = 0;
          applyStatus(data);
        })
        .catch(function () {
          if (stopped) return;
          handlePollFailure(MSG.retry);
        })
        .then(function () {
          inFlight = false;
          if (pendingImmediate && !stopped && !document.hidden) {
            pendingImmediate = false;
            if (pollTimer) {
              window.clearTimeout(pollTimer);
              pollTimer = null;
            }
            scheduleNext(0);
          }
        });
    }

    // -------------------------------------------------------------------- submit
    function fallbackNativeSubmit(form) {
      submitting = false;
      // 网络异常 / 非 JSON / 后端返回 HTML（未识别 fetch）：回退原生表单提交（303 流程）。
      // 按钮保持禁用，避免导航前重复点击。
      try {
        HTMLFormElement.prototype.submit.call(form);
      } catch (_error) {
        try {
          form.submit();
        } catch (_error2) {
          /* ignore */
        }
      }
    }

    function restoreAfterSubmitError(nokey) {
      setBusyAttr(false);
      setSpinner(false);
      setRefreshLink(false);
      if (state === "failed") {
        setCtaMode("error");
        if (qs("[data-deep-submit]")) {
          setButton("重新生成建模速读", false);
          setHeading("重新生成建模速读");
        }
      } else {
        setState("idle");
        setCtaMode("idle");
        if (qs("[data-deep-submit]")) {
          setButton("生成建模速读", false);
          setHeading("按需生成建模速读");
        }
      }
      if (nokey) setStatus("尚未配置模型 API Key");
    }

    function handleSubmitError(response, data) {
      var status = response ? response.status : 0;
      var error = data && data.error ? String(data.error) : "";
      var message = data && data.message ? String(data.message) : "";
      var nokey = error === "nokey" || (status === 409 && (!error || looksLikeNokey(message)));
      var reason = "";
      if (nokey) {
        reason = MSG.nokey;
      } else if (error === "paper_not_found") {
        reason = message || MSG.paperGone;
      } else if (message) {
        reason = message;
      } else if (error) {
        reason = "生成请求失败（" + error + "），请稍后重试。";
      } else {
        reason = MSG.submitFailed + (status ? "（HTTP " + status + "）" : "");
      }
      restoreAfterSubmitError(nokey);
      showError(reason, nokey || looksLikeNokey(reason));
      if (!nokey) setStatus("未能开始生成");
    }

    function startSubmit(form) {
      submitting = true;
      hideError();
      hideNotice();
      setBusyAttr(true);
      setCtaMode("busy");
      setButton("正在加入队列…", true);
      setStatus(MSG.submitting);
      setSpinner(true);
      setRefreshLink(false);
      var action = form.getAttribute("action") || "";
      requestJson(
        action,
        {
          method: "POST",
          body: new FormData(form),
          credentials: "same-origin",
          headers: { Accept: "application/json", "X-Requested-With": "fetch" }
        },
        SUBMIT_TIMEOUT_MS
      )
        .then(function (result) {
          var response = result.response;
          var data = result.data;
          // 网络异常 / 超时 / 非 JSON / 被重定向到 HTML：回退原生表单提交，绝不静默失败。
          if (result.networkError || !response || !data || typeof data !== "object") {
            fallbackNativeSubmit(form);
            return;
          }
          if (!response.ok || data.ok !== true) {
            submitting = false;
            handleSubmitError(response, data);
            return;
          }
          submitting = false;
          // 已有有效缓存时后端会直接返回 done + html：立即原地渲染，不再轮询。
          if (typeof data.html === "string" && data.html) {
            applyDone(data);
            return;
          }
          if (data.state === "done") {
            // done 但未带 html（少见）：立即查一次状态拿片段。
            setState("done");
            setBusyAttr(true);
            setCtaMode("busy");
            setButton(MSG.running, true);
            setSpinner(true);
            setRefreshLink(true);
            setStatus(MSG.loading);
            pollStartedAt = Date.now();
            startPolling();
            return;
          }
          var nextState = data.state === "running" ? "running" : "queued";
          applyBusyState(nextState, { attempts: 0 });
          pollStartedAt = Date.now();
          startPolling();
        })
        .catch(function () {
          fallbackNativeSubmit(form);
        });
    }

    function onSubmit(event) {
      var form = event.target;
      if (!form || !form.hasAttribute || !form.hasAttribute("data-deep-form")) return;
      event.preventDefault();
      if (submitting) return;
      if (state === "queued" || state === "running") return; // 生成中忽略重复提交
      startSubmit(form);
    }

    // ------------------------------------------------------------------- init
    root.addEventListener("submit", onSubmit);

    if (state === "done" && hasResult) {
      // 服务端已内联结果：不轮询（可能由旧 ?deep=queued 刷新而来）。
      setState("done");
      hideNotice();
      setBusyAttr(false);
      setSpinner(false);
      setRefreshLink(false);
      cleanDeepParam();
      return;
    }

    if (state === "queued" || state === "running") {
      // 刷新时任务仍在排队/生成：按钮禁用 + 自动恢复轮询。
      applyBusyState(state, {});
      startPolling();
    } else if (state === "idle" && legacyStatus === "queued") {
      // 旧版 ?deep=queued：服务端可能还不知道任务状态，尝试轮询，由状态接口给出真实状态。
      applyBusyState("queued", {});
      setStatus("已加入队列，正在获取生成进度…");
      startPolling();
    } else if (state === "done" && !hasResult) {
      // 极端不一致：状态 done 但没有可内联的结果；立即查状态（拿 html 或兜底刷新）。
      setBusyAttr(true);
      setCtaMode("busy");
      setButton(MSG.running, true);
      setSpinner(true);
      setRefreshLink(true);
      setStatus(MSG.loading);
      startPolling();
    } else if (state === "failed") {
      // 服务端已渲染错误原因与“重新生成建模速读”按钮；不轮询，点击重试走同一表单。
      setCtaMode("error");
      setBusyAttr(false);
      setSpinner(false);
      setRefreshLink(false);
    } else if (state === "idle") {
      setBusyAttr(false);
      setSpinner(false);
      setRefreshLink(false);
      if (legacyStatus === "nokey" && !qs("[data-deep-submit]")) {
        // 旧版 ?deep=nokey 且未配置 Key：服务端已展示错误与设置链接，不轮询。
        setCtaMode("error");
      }
    }

    // 页面隐藏时暂停轮询；恢复可见时立即检查一次（不等待退避定时器）。
    document.addEventListener("visibilitychange", function () {
      if (stopped) return;
      if (document.hidden) {
        if (pollTimer) {
          window.clearTimeout(pollTimer);
          pollTimer = null;
        }
        return;
      }
      if (inFlight) {
        pendingImmediate = true;
        return;
      }
      if (pollTimer) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
      poll();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
