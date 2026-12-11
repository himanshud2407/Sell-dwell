(function () {
  "use strict";

  var STORAGE_KEY = "sell_dwell_attribution";
  var ATTR_KEYS = ["srd", "campaign_id", "utm_source", "utm_medium", "utm_campaign"];

  function detectScriptConfig() {
    var script = document.currentScript;
    if (!script) {
      var scripts = document.getElementsByTagName("script");
      for (var i = scripts.length - 1; i >= 0; i--) {
        if (scripts[i].src && scripts[i].src.indexOf("sell-dwell.js") !== -1) {
          script = scripts[i];
          break;
        }
      }
    }

    var apiBase = window.location.origin;
    var project = null;
    var campaign = null;

    if (script) {
      if (script.src) {
        try {
          apiBase = new URL(script.src).origin;
        } catch (e) {
          // Fallback to window.location.origin
        }
      }
      project = script.getAttribute("data-project") || null;
      campaign = script.getAttribute("data-campaign") || null;
    }

    return {
      apiBase: apiBase,
      project: project,
      campaign: campaign,
    };
  }

  var CONFIG = detectScriptConfig();
  var API_BASE = CONFIG.apiBase;

  function getAttribution() {
    var stored = {};
    try {
      var raw = window.sessionStorage.getItem(STORAGE_KEY);
      if (raw) {
        stored = JSON.parse(raw) || {};
      }
    } catch (e) {
      stored = {};
    }

    var params = new URLSearchParams(window.location.search || "");
    var updated = false;
    ATTR_KEYS.forEach(function (key) {
      var val = params.get(key);
      if (val && val.trim()) {
        stored[key] = val.trim();
        updated = true;
      }
    });

    if (updated) {
      try {
        window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(stored));
      } catch (e) {
        // Ignore storage quota errors
      }
    }
    return stored;
  }

  function isSafeRedirectUrl(url) {
    if (!url || typeof url !== "string") return false;
    var trimmed = url.trim();
    return (
      trimmed.indexOf("https://") === 0 ||
      trimmed.indexOf("http://") === 0 ||
      trimmed.indexOf("/") === 0
    );
  }

  function createStatusEl() {
    var el = document.createElement("div");
    el.style.marginTop = "8px";
    el.style.fontSize = "14px";
    return el;
  }

  function renderWebForm(container, formKey, attribution) {
    fetch(API_BASE + "/api/v1/sdk/forms/" + encodeURIComponent(formKey))
      .then(function (res) {
        if (!res.ok) throw new Error("Form unavailable");
        return res.json();
      })
      .then(function (cfg) {
        container.textContent = "";
        var form = document.createElement("form");
        form.className = "sell-dwell-form";

        (cfg.fields || []).forEach(function (fieldCfg) {
          var wrapper = document.createElement("div");
          wrapper.style.marginBottom = "10px";

          if (fieldCfg.type !== "hidden") {
            var label = document.createElement("label");
            label.textContent = fieldCfg.label || fieldCfg.name;
            label.style.display = "block";
            label.style.marginBottom = "4px";
            wrapper.appendChild(label);
          }

          var input =
            fieldCfg.type === "textarea"
              ? document.createElement("textarea")
              : document.createElement("input");
          if (fieldCfg.type !== "textarea") {
            input.type = fieldCfg.type || "text";
          }
          input.name = fieldCfg.name;
          input.required = Boolean(fieldCfg.required);
          input.style.width = "100%";
          input.style.padding = "8px";
          input.style.boxSizing = "border-box";
          wrapper.appendChild(input);
          form.appendChild(wrapper);
        });

        var submitBtn = document.createElement("button");
        submitBtn.type = "submit";
        submitBtn.textContent = "Submit";
        submitBtn.style.padding = "8px 16px";
        submitBtn.style.cursor = "pointer";
        form.appendChild(submitBtn);

        var statusEl = createStatusEl();
        form.appendChild(statusEl);

        form.addEventListener("submit", function (evt) {
          evt.preventDefault();
          submitBtn.disabled = true;
          statusEl.textContent = "Submitting...";
          statusEl.style.color = "#475569";

          var payload = {
            srd: attribution.srd || undefined,
            campaign_id: attribution.campaign_id || undefined,
            utm_source: attribution.utm_source || undefined,
            page_url: window.location.href,
          };

          var elements = form.elements;
          for (var i = 0; i < elements.length; i++) {
            var el = elements[i];
            if (el.name) {
              payload[el.name] = el.value;
            }
          }

          fetch(API_BASE + "/api/v1/sdk/forms/" + encodeURIComponent(formKey) + "/submit", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          })
            .then(function (res) {
              return res.json().then(function (data) {
                if (!res.ok) {
                  throw new Error(data.detail || "Submission failed");
                }
                return data;
              });
            })
            .then(function (data) {
              statusEl.textContent = data.thank_you_message || "Submitted!";
              statusEl.style.color = "#15803d";
              form.reset();
              if (isSafeRedirectUrl(data.redirect_url)) {
                window.location.assign(data.redirect_url);
              }
            })
            .catch(function (err) {
              statusEl.textContent = err.message || "Unable to submit form.";
              statusEl.style.color = "#b91c1c";
            })
            .finally(function () {
              submitBtn.disabled = false;
            });
        });

        container.appendChild(form);
      })
      .catch(function () {
        // Leave container empty if form is inactive or missing
      });
  }

  function extractAutoCapturePayload(form, attribution) {
    var payload = {
      srd: attribution.srd || undefined,
      campaign_id: attribution.campaign_id || CONFIG.campaign || undefined,
      utm_source: attribution.utm_source || undefined,
      project_name: CONFIG.project || undefined,
      page_url: window.location.href,
    };

    var elements = form.elements;
    for (var i = 0; i < elements.length; i++) {
      var el = elements[i];
      if (!el || el.disabled) continue;
      var tag = (el.tagName || "").toLowerCase();
      if (tag !== "input" && tag !== "textarea" && tag !== "select") continue;

      var type = (el.type || "").toLowerCase();
      if (type === "submit" || type === "button" || type === "reset" || type === "file" || type === "password") {
        continue;
      }
      if ((type === "checkbox" || type === "radio") && !el.checked) {
        continue;
      }

      var val = (el.value || "").trim();
      if (!val) continue;

      if (el.name) {
        payload[el.name] = val;
      }

      // Smart fallback for custom input names
      if (type === "tel" && !payload.phone && !payload.mobile && !payload.contact_no && !payload.phone_number) {
        payload.phone = val;
      } else if (type === "email" && !payload.email && !payload.email_id) {
        payload.email = val;
      } else if (
        type === "text" &&
        !payload.name &&
        !payload.full_name &&
        !payload.lead_name &&
        /name/i.test((el.name || "") + " " + (el.placeholder || "") + " " + (el.id || ""))
      ) {
        payload.name = val;
      }
    }

    var hasPhone = Boolean(payload.phone || payload.mobile || payload.contact_no || payload.phone_number);
    var hasEmail = Boolean(payload.email || payload.email_id);
    if (!hasPhone && !hasEmail) {
      return null;
    }

    return payload;
  }

  function initAutoCapture(attribution) {
    document.addEventListener(
      "submit",
      function (evt) {
        var form = evt.target;
        if (!form || !form.tagName || form.tagName.toLowerCase() !== "form") return;
        if (form.classList.contains("sell-dwell-form") || form.hasAttribute("data-no-sell-dwell")) return;

        var payload = extractAutoCapturePayload(form, attribution);
        if (!payload) return;

        try {
          fetch(API_BASE + "/api/v1/sdk/capture", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
            keepalive: true,
          }).catch(function () {
            // Do not disrupt host website form flow
          });
        } catch (e) {
          // Ignore network errors
        }
      },
      true
    );
  }

  function init() {
    var attribution = getAttribution();

    var formNodes = document.querySelectorAll("[data-form-id]");
    for (var i = 0; i < formNodes.length; i++) {
      var formKey = formNodes[i].getAttribute("data-form-id");
      if (formKey) {
        renderWebForm(formNodes[i], formKey, attribution);
      }
    }

    initAutoCapture(attribution);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
