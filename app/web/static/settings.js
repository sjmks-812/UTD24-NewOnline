/* Settings: AI provider quick-fill. Progressive enhancement only — every
   field remains editable and the form still works with JavaScript disabled. */
(function () {
  "use strict";

  var form = document.querySelector("[data-llm-form]");
  if (!form) return;
  var provider = form.querySelector("[data-llm-provider]");
  if (!provider) return;

  var fields = {
    base_url: form.querySelector("#llm_base_url"),
    model: form.querySelector("#llm_model"),
    input_price: form.querySelector("#llm_input_price_per_million_cny"),
    output_price: form.querySelector("#llm_output_price_per_million_cny")
  };
  var thinkingRow = form.querySelector("[data-llm-thinking-row]");
  var thinkingCheckbox = form.querySelector("#llm_thinking_enabled");

  function isDeepSeekUrl(value) {
    var raw = String(value || "").trim();
    if (!raw) return false;
    try {
      var host = new URL(raw).hostname.toLowerCase();
      return host === "deepseek.com" || host.endsWith(".deepseek.com");
    } catch (err) {
      return false;
    }
  }

  // `thinking` is a DeepSeek-only request field; hide the switch for other
  // services so users are not misled into thinking it enables reasoning there.
  function syncThinking() {
    if (!thinkingRow || !thinkingCheckbox) return;
    var supported = isDeepSeekUrl(fields.base_url ? fields.base_url.value : "");
    thinkingRow.hidden = !supported;
    thinkingCheckbox.disabled = !supported;
  }

  function selectedOption() {
    return provider.options[provider.selectedIndex];
  }

  function applyProvider(option, shouldClearCustom) {
    if (!option) return;
    var key = option.value || "custom";
    var preset = {
      base_url: option.getAttribute("data-base-url") || "",
      model: option.getAttribute("data-model") || "",
      input_price: option.getAttribute("data-input-price") || "",
      output_price: option.getAttribute("data-output-price") || ""
    };
    if (key === "custom") {
      if (shouldClearCustom) {
        fields.base_url.value = "";
        fields.model.value = "";
        fields.input_price.value = "";
        fields.output_price.value = "";
        fields.base_url.focus();
      }
    } else {
      for (var name in preset) {
        if (!Object.prototype.hasOwnProperty.call(preset, name)) continue;
        if (fields[name]) fields[name].value = preset[name];
      }
    }
    syncThinking();
  }

  provider.addEventListener("change", function () {
    applyProvider(selectedOption(), true);
  });

  if (fields.base_url) {
    fields.base_url.addEventListener("input", syncThinking);
    fields.base_url.addEventListener("change", syncThinking);
  }

  // Initial state comes from the server; only sync the DeepSeek-only switch.
  syncThinking();
})();
