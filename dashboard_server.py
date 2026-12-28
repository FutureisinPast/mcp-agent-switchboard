"""Local loopback web dashboard and CLI helpers for owner settings."""

from __future__ import annotations

import argparse
import copy
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import labour_mix
import model_releases
import model_roles
import owner_settings
from atomic_io import atomic_write_text
from switchboard_version import BROKER_VERSION

MAX_BODY_BYTES = 262144
IDLE_TIMEOUT_SECONDS = 60 * 60
HEARTBEAT_TIMEOUT_SECONDS = 180
STARTUP_HEARTBEAT_TIMEOUT_SECONDS = 600
LAUNCH_LOG_FILE = "dashboard-launch.log"
READY_MARKER_FILE = "dashboard-ready.json"
_LAUNCH_LOG_MAX_LINES = 200
_SENSITIVE_URL_RE = re.compile(r"https?://\S+|#t=\S+", re.IGNORECASE)
_NONCE_PLACEHOLDER = "__SWITCHBOARD_CSP_NONCE__"

_HOSTS = ("claude", "codex", "gemini")
_COMPLEXITIES = ("bounded", "architecture", "critical")
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_RANK = {name: idx for idx, name in enumerate(_EFFORT_ORDER)}
_VENDOR_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
_CODEX_UNKNOWN_EFFORTS = ["low", "medium", "high", "xhigh"]
_EVALUATOR_ANTIGRAVITY_FALLBACK_EFFORTS = ["high", "xhigh"]

_OPTIONS_BASE: dict[str, Any] = {
    "hosts": list(_HOSTS),
    "efforts": {
        "antigravity": ["low", "medium", "high", "xhigh"],
        "codex": _VENDOR_EFFORTS,
        "claude": _VENDOR_EFFORTS,
    },
    "labour": {
        "native": ["reader", "workhorse"],
        "codex": ["luna", "sol", "astra"],
        "claude": ["haiku", "sonnet", "opus", "fable"],
    },
    "review": {
        "native": ["workhorse"],
        "codex": ["luna", "sol", "astra"],
        "claude": ["haiku", "sonnet", "opus", "fable"],
    },
    "evaluator": {
        "agents": ["auto", "off", "antigravity", "codex", "claude"],
        "antigravity": ["neon", "carbon"],
        "codex": ["luna", "sol", "astra"],
        "claude": ["sonnet", "opus"],
    },
    "verdict": {
        "codex": ["luna", "sol", "astra"],
        "claude": ["opus", "fable"],
    },
}

_NATIVE_MODELS_PER_HOST: dict[str, dict[str, list[str]]] = {
    "labour": {
        "claude": ["reader", "workhorse", "opus", "fable"],
        "codex": ["reader", "workhorse"],
        "gemini": [],
    },
    "review": {
        "claude": ["reader", "workhorse", "opus", "fable"],
        "codex": ["reader", "workhorse"],
        "gemini": [],
    },
}

_NATIVE_LABELS_PER_HOST: dict[str, dict[str, str]] = {
    "claude": {
        "native:reader": "Claude Haiku (this host, native)",
        "native:workhorse": "Claude Sonnet (this host, native)",
        "native:opus": "Claude Opus (this host, native)",
        "native:fable": "Claude Fable (this host, native)",
    },
    "codex": {
        "native:reader": "Codex Luna (this host, native)",
        "native:workhorse": "Codex Sol (this host, native)",
    },
    "gemini": {},
}

_LABELS: dict[str, str] = {
    "auto": "Automatic",
    "off": "No evaluator",
    "native:workhorse": "Native workhorse (Sonnet / Sol)",
    "native:reader": "Native reader (Haiku / Luna)",
    "native:opus": "Claude Opus (this host, native)",
    "native:fable": "Claude Fable (this host, native)",
    "codex:luna": "Codex Luna (newest)",
    "codex:sol": "Codex Sol (newest)",
    "codex:astra": "Codex Astra (newest, decision tier)",
    "claude:haiku": "Claude Haiku",
    "claude:sonnet": "Claude Sonnet",
    "claude:opus": "Claude Opus",
    "claude:fable": "Claude Fable",
    "antigravity:neon": "Gemini Neon (newest)",
    "antigravity:carbon": "Gemini Carbon (newest)",
    "antigravity:hydrogen": "Gemini Hydrogen (newest)",
    "antigravity:flash": "Gemini Flash (newest)",
}

_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Switchboard Settings</title>
<style nonce="__SWITCHBOARD_CSP_NONCE__">
:root {
  --bg: #f6f7f9;
  --surface: #ffffff;
  --surface-alt: #f0f2f5;
  --border: #d8dde6;
  --text: #161b22;
  --muted: #59636e;
  --accent: #2563eb;
  --accent-hover: #1d4ed8;
  --accent-text: #ffffff;
  --ok-bg: #e7f6ec;
  --ok-fg: #116329;
  --err-bg: #fdecec;
  --err-fg: #b42318;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f1318;
    --surface: #171c23;
    --surface-alt: #1f2630;
    --border: #2c3542;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #3b82f6;
    --accent-hover: #60a5fa;
    --accent-text: #0b111a;
    --ok-bg: #122b1b;
    --ok-fg: #6ee79a;
    --err-bg: #321618;
    --err-fg: #fca5a5;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  font-size: 14px;
  line-height: 1.45;
  background: var(--bg);
  color: var(--text);
}
main {
  max-width: 920px;
  margin: 0 auto;
  padding: 16px 12px 48px;
}
header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
  margin-bottom: 16px;
}
h1 {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
}
.meta {
  color: var(--muted);
  font-size: 12px;
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 14px;
  margin-bottom: 14px;
}
.card h2 {
  margin: 0 0 10px;
  font-size: 16px;
  font-weight: 600;
}
.card h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}
.row-between {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.toggle-label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  font-weight: 500;
}
.host-card {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 12px;
  margin-top: 10px;
}
.host-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.total-pill {
  font-size: 12px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
}
.total-ok {
  background: var(--ok-bg);
  color: var(--ok-fg);
}
.total-bad {
  background: var(--err-bg);
  color: var(--err-fg);
}
.slot-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.slot-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px;
}
.slot-row select,
.field-grid select,
.field-grid input {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 5px 8px;
  font: inherit;
  min-width: 0;
}
.slot-model {
  flex: 2 1 180px;
}
.slot-effort {
  flex: 0 1 105px;
}
.slot-slider-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 2 1 180px;
  min-width: 0;
}
.slot-range {
  flex: 1 1 90px;
  min-width: 70px;
  accent-color: var(--accent);
}
.slot-num {
  width: 64px;
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 4px 6px;
  font: inherit;
}
.slot-share {
  font-size: 12px;
  color: var(--muted);
  white-space: nowrap;
}
.host-actions {
  margin-top: 8px;
}
.stage-block {
  margin-top: 12px;
}
.field-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 10px 14px;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.field label {
  font-size: 12px;
  color: var(--muted);
  font-weight: 500;
}
.fixed-note {
  margin-top: 10px;
  font-size: 13px;
  color: var(--muted);
}
.exp-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 10px;
}
.exp-box {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
button {
  font: inherit;
  border-radius: 6px;
  padding: 6px 12px;
  cursor: pointer;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
}
button.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-text);
  font-weight: 600;
}
button.primary:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}
button.small {
  padding: 4px 8px;
  font-size: 12px;
}
button:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.actions-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
}
.status {
  margin-top: 10px;
  padding: 8px 10px;
  border-radius: 6px;
  font-size: 13px;
}
.status-ok {
  background: var(--ok-bg);
  color: var(--ok-fg);
}
.status-err {
  background: var(--err-bg);
  color: var(--err-fg);
}
.status ul {
  margin: 4px 0 0 18px;
  padding: 0;
}
.host-header-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.mode-switch {
  display: inline-flex;
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  background: var(--surface);
}
.mode-btn {
  border: 0;
  border-radius: 0;
  padding: 3px 9px;
  font-size: 12px;
  background: transparent;
  color: var(--muted);
}
.mode-btn + .mode-btn {
  border-left: 1px solid var(--border);
}
.mode-btn.active {
  background: var(--accent);
  color: var(--accent-text);
  font-weight: 600;
}
.mode-hint {
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 8px;
}
.hidden {
  display: none;
}
</style>
</head>
<body>
<main>
  <header>
    <h1>Agent Switchboard Settings</h1>
    <div id="header-meta" class="meta">Loading...</div>
  </header>

  <div id="token-banner" class="status status-err hidden"></div>

  <section class="card" id="section-labour">
    <div class="row-between">
      <h2>Labour split</h2>
      <label class="toggle-label">
        <input type="checkbox" id="labour-enabled">
        <span>Use this split</span>
      </label>
    </div>
    <div id="hosts-container"></div>
  </section>

  <section class="card" id="section-review">
    <h2>Review</h2>
    <div id="review-container"></div>
  </section>

  <section class="card" id="section-decision">
    <div class="row-between">
      <h2>Decisions</h2>
      <div class="field">
        <label for="dec-fable">Fable</label>
        <select id="dec-fable">
          <option value="ask">Ask me each time</option>
          <option value="on_request">On request</option>
          <option value="never">Never</option>
        </select>
      </div>
    </div>
    <div id="decision-container"></div>
  </section>

  <section class="card" id="section-expensive">
    <h2>Expensive Gemini models</h2>
    <div id="expensive-container" class="exp-grid"></div>
    <div class="actions-bar">
      <button type="button" id="save-settings-btn" class="primary">Save settings</button>
      <button type="button" id="reload-state-btn" class="hidden">Reload</button>
    </div>
    <div id="moved-notice" class="fixed-note hidden"></div>
    <div id="settings-status" class="status hidden"></div>
  </section>
</main>

<script nonce="__SWITCHBOARD_CSP_NONCE__">
(function() {
  "use strict";


  const HOST_LABELS = {
    claude: "Claude",
    codex: "Codex",
    gemini: "Antigravity"
  };
  const COMPLEXITIES = [
    ["bounded", "Bounded"],
    ["architecture", "Architecture"],
    ["critical", "Critical"]
  ];
  const GROUP_LABELS = {
    antigravity: "Gemini (Antigravity)",
    native: "This host (native subagent)",
    codex: "Codex CLI",
    claude: "Claude CLI",
    auto: "Evaluator",
    off: "Evaluator"
  };
  const NO_EFFORT_AGENTS = ["native", "auto", "off"];
  const DISCOVERY_POLL_MS = 3000;
  const DISCOVERY_POLL_MAX = 15;
  const OPTIONS_REFRESH_MS = 600000;

  function extractToken() {
    const hash = window.location.hash || "";
    const raw = hash.startsWith("#") ? hash.slice(1) : hash;
    return new URLSearchParams(raw).get("t") || "";
  }

  const authToken = extractToken();
  let appState = null;
  let draftSettings = null;
  let lists = [];
  let discoveryPollCount = 0;
  let optionsRefreshTimer = null;
  let renderedOptions = "";

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function showStatus(el, ok, messages) {
    el.textContent = "";
    el.className = "status " + (ok ? "status-ok" : "status-err");
    if (!Array.isArray(messages) || messages.length <= 1) {
      el.textContent = Array.isArray(messages) ? (messages[0] || "") : String(messages || "");
      return;
    }
    const title = document.createElement("div");
    title.textContent = "Could not save:";
    const list = document.createElement("ul");
    for (const msg of messages) {
      const li = document.createElement("li");
      li.textContent = msg;
      list.appendChild(li);
    }
    el.appendChild(title);
    el.appendChild(list);
  }

  function clearStatus(el) {
    el.textContent = "";
    el.className = "status hidden";
  }

  async function apiFetch(url, options) {
    const headers = Object.assign({}, (options && options.headers) || {});
    headers["X-Switchboard-Token"] = authToken;
    const resp = await fetch(url, Object.assign({}, options || {}, { headers: headers }));
    let data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    return { status: resp.status, ok: resp.ok, data: data };
  }

  function labelFor(value, host) {
    if (host && appState.options && appState.options.native_labels) {
      const hostLabels = appState.options.native_labels[host];
      if (hostLabels && hostLabels[value]) return hostLabels[value];
    }
    const labels = (appState.options && appState.options.labels) || {};
    if (labels[value]) return labels[value];
    const i = value.indexOf(":");
    return i < 0 ? value : value.slice(i + 1);
  }

  function choiceValues(lane, host) {
    const models = appState.options.models[lane] || {};
    const out = [];
    if (lane === "labour" || lane === "review") {
      const nativeByLane = (appState.options.native_models || {})[lane] || {};
      for (const agent of ["antigravity", "native", "codex", "claude"]) {
        if (agent === "native") {
          const nativeList = Object.prototype.hasOwnProperty.call(nativeByLane, host)
            ? (nativeByLane[host] || [])
            : (host === "gemini" ? [] : (models.native || []));
          for (const m of nativeList) out.push("native:" + m);
          continue;
        }
        if (agent === host) {
          if (host === "codex") {
            for (const m of (models.codex || [])) {
              if (m !== "luna" && m !== "sol") out.push("codex:" + m);
            }
          }
          continue;
        }
        for (const m of (models[agent] || [])) out.push(agent + ":" + m);
      }
    } else if (lane === "evaluator") {
      for (const agent of (models.agents || [])) {
        if (agent === "auto" || agent === "off") {
          out.push(agent);
        } else {
          for (const m of (models[agent] || [])) out.push(agent + ":" + m);
        }
      }
    } else {
      for (const agent of ["codex", "claude"]) {
        for (const m of (models[agent] || [])) out.push(agent + ":" + m);
      }
    }
    return out;
  }

  function slotValue(slot) {
    if (slot.agent === "auto" || slot.agent === "off") return slot.agent;
    if (slot.agent === "native") return "native:" + (slot.model || slot.role || "workhorse");
    return String(slot.agent) + ":" + String(slot.model || "");
  }

  function effortsFor(lane, agent, value) {
    const byModel = appState.options.efforts_by_model || {};
    if (value && Object.prototype.hasOwnProperty.call(byModel, value) && Array.isArray(byModel[value])) {
      return byModel[value];
    }
    if (NO_EFFORT_AGENTS.includes(agent)) return [];
    if (lane === "evaluator" && agent === "antigravity") return ["high", "xhigh"];
    return (appState.options.efforts || {})[agent] || [];
  }

  function nativeEfforts(host, value) {
    if (host === "claude") return ["low", "medium", "high", "xhigh", "max"];
    const byModel = appState.options.efforts_by_model || {};
    const key = value === "native:reader" ? "codex:luna" : "codex:sol";
    if (Array.isArray(byModel[key]) && byModel[key].length > 0) return byModel[key];
    return ["minimal", "low", "medium", "high", "xhigh", "max"];
  }

  function defaultEffort(value, efforts) {
    const defaultsByModel = appState.options.default_effort_by_model || {};
    const modelDefault = value && defaultsByModel[value];
    if (modelDefault && efforts.includes(modelDefault)) return modelDefault;
    if (efforts.includes("high")) return "high";
    return efforts[0];
  }

  function uniqueSlotId(base, slots, selfIndex) {
    let slug = String(base).toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
    if (!slug || !/^[a-z0-9]/.test(slug)) slug = "slot";
    slug = slug.slice(0, 32);
    const used = new Set();
    slots.forEach(function(s, i) {
      if (i !== selfIndex && s.id) used.add(s.id);
    });
    if (!used.has(slug)) return slug;
    for (let n = 2; n < 1000; n++) {
      const suffix = "-" + n;
      const candidate = slug.slice(0, 32 - suffix.length) + suffix;
      if (!used.has(candidate)) return candidate;
    }
    return slug;
  }

  function makeSlot(lane, value, prev, slots, index) {
    const i = value.indexOf(":");
    const agent = i < 0 ? value : value.slice(0, i);
    const model = i < 0 ? "" : value.slice(i + 1);
    const slot = { id: "", agent: agent, percent: prev.percent };
    if (agent === "antigravity") {
      slot.model = model;
      if (lane === "labour") slot.role = prev.role === "reader" ? "reader" : "workhorse";
    } else if (agent === "native") {
      if (model === "reader" || model === "workhorse") {
        slot.role = model;
      } else {
        slot.model = model;
        slot.role = "workhorse";
      }
    } else if (agent === "codex" || agent === "claude") {
      slot.model = model;
    }
    const efforts = effortsFor(lane, agent, value);
    if (efforts && efforts.length > 0) {
      slot.effort = efforts.includes(prev.effort) ? prev.effort : defaultEffort(value, efforts);
    } else {
      slot.effort = null;
    }
    slot.id = uniqueSlotId(agent === "auto" || agent === "off" ? agent : agent + "-" + model, slots, index);
    return slot;
  }

  function buildModelSelect(lane, host, slot) {
    const select = document.createElement("select");
    select.className = "slot-model";
    select.setAttribute("aria-label", "Model");
    const values = choiceValues(lane, host);
    const current = slotValue(slot);
    const missingCurrent = current && !values.includes(current);
    const renderValues = missingCurrent ? values.concat([current]) : values;
    const groups = {};
    for (const v of renderValues) {
      const agent = v.includes(":") ? v.slice(0, v.indexOf(":")) : v;
      const gkey = GROUP_LABELS[agent] || agent;
      if (!groups[gkey]) {
        const og = document.createElement("optgroup");
        og.label = gkey;
        groups[gkey] = og;
        select.appendChild(og);
      }
      const o = document.createElement("option");
      o.value = v;
      if (missingCurrent && v === current) {
        o.textContent = current + " (saved)";
        o.selected = true;
      } else {
        o.textContent = labelFor(v, host);
      }
      groups[gkey].appendChild(o);
    }
    select.value = current;
    return select;
  }

  function getReviewMode(host) {
    const modes = draftSettings && draftSettings.review_mix && draftSettings.review_mix.modes;
    return modes && modes[host] === "all" ? "all" : "split";
  }

  function setReviewMode(host, mode) {
    if (!draftSettings.review_mix.modes || typeof draftSettings.review_mix.modes !== "object") {
      draftSettings.review_mix.modes = {};
    }
    draftSettings.review_mix.modes[host] = mode;
  }

  function getEvaluatorMode(complexity) {
    const tier = draftSettings && draftSettings.decision && draftSettings.decision[complexity];
    return tier && tier.evaluator_mode === "all" ? "all" : "split";
  }

  function setEvaluatorMode(complexity, mode) {
    draftSettings.decision[complexity].evaluator_mode = mode;
  }

  function updateTotals() {
    let allOk = true;
    for (const item of lists) {
      if (item.mode === "all") continue;
      let total = 0;
      let valid = item.slots.length > 0;
      for (const slot of item.slots) {
        const p = slot.percent;
        if (!Number.isInteger(p) || p < 0 || p > 100) {
          valid = false;
        } else {
          total += p;
        }
      }
      if (valid && total === 100) {
        item.badge.textContent = "Total 100%";
        item.badge.className = "total-pill total-ok";
      } else {
        item.badge.textContent = "Total " + total + "% - must be 100";
        item.badge.className = "total-pill total-bad";
        allOk = false;
      }
    }
    const saveBtn = document.getElementById("save-settings-btn");
    if (saveBtn) saveBtn.disabled = !authToken || !allOk;
  }

  function renderSlotList(container, slots, cfg) {
    const lane = cfg.lane;
    const hasModeSwitch = cfg.mode === "split" || cfg.mode === "all";
    const isAskAll = cfg.mode === "all";
    const shareMap = cfg.shares || {};
    const shareSum = Object.values(shareMap).reduce(function(a, b) {
      return a + Number(b || 0);
    }, 0);

    const hdr = document.createElement("div");
    hdr.className = "host-header";
    const hdrLeft = document.createElement("div");
    hdrLeft.className = "host-header-main";
    const title = document.createElement("h3");
    title.textContent = cfg.title;
    hdrLeft.appendChild(title);
    if (hasModeSwitch) {
      const sw = document.createElement("div");
      sw.className = "mode-switch";
      sw.setAttribute("role", "group");
      sw.setAttribute("aria-label", cfg.title + " mode");
      for (const opt of [["split", "Split the work"], ["all", "Ask all"]]) {
        const btn = document.createElement("button");
        btn.type = "button";
        const active = cfg.mode === opt[0];
        btn.className = "mode-btn" + (active ? " active" : "");
        btn.setAttribute("aria-pressed", active ? "true" : "false");
        btn.textContent = opt[1];
        btn.addEventListener("click", function() {
          if (cfg.mode === opt[0]) return;
          cfg.onModeChange(opt[0]);
          renderEditors();
        });
        sw.appendChild(btn);
      }
      hdrLeft.appendChild(sw);
    }
    const badge = document.createElement("span");
    badge.className = isAskAll ? "total-pill hidden" : "total-pill";
    hdr.appendChild(hdrLeft);
    hdr.appendChild(badge);
    container.appendChild(hdr);

    if (isAskAll && cfg.askAllHint) {
      const hint = document.createElement("div");
      hint.className = "mode-hint";
      hint.textContent = cfg.askAllHint;
      container.appendChild(hint);
    }

    const list = document.createElement("div");
    list.className = "slot-list";

    slots.forEach(function(slot, idx) {
      const row = document.createElement("div");
      row.className = "slot-row";

      const modelSelect = buildModelSelect(lane, cfg.host, slot);
      modelSelect.addEventListener("change", function() {
        slots[idx] = makeSlot(lane, modelSelect.value, slot, slots, idx);
        renderEditors();
      });
      row.appendChild(modelSelect);

      const value = slotValue(slot);
      const efforts = effortsFor(lane, slot.agent, value);
      if (slot.agent === "native" && cfg.host !== "gemini") {
        const nEfforts = nativeEfforts(cfg.host, value);
        if (slot.effort !== null && slot.effort !== undefined && !nEfforts.includes(slot.effort)) {
          slot.effort = null;
        }
        const nativeEffortSelect = document.createElement("select");
        nativeEffortSelect.className = "slot-effort";
        nativeEffortSelect.setAttribute("aria-label", "Effort");
        const roleDefault = document.createElement("option");
        roleDefault.value = "";
        roleDefault.textContent = "Role default";
        nativeEffortSelect.appendChild(roleDefault);
        for (const eff of nEfforts) {
          const o = document.createElement("option");
          o.value = eff;
          o.textContent = eff;
          nativeEffortSelect.appendChild(o);
        }
        nativeEffortSelect.value = slot.effort || "";
        nativeEffortSelect.addEventListener("change", function() {
          slot.effort = nativeEffortSelect.value === "" ? null : nativeEffortSelect.value;
        });
        row.appendChild(nativeEffortSelect);
      } else if (efforts && efforts.length > 0) {
        if (!efforts.includes(slot.effort)) {
          slot.effort = defaultEffort(value, efforts);
        }
        const effortSelect = document.createElement("select");
        effortSelect.className = "slot-effort";
        effortSelect.setAttribute("aria-label", "Effort");
        for (const eff of efforts) {
          const o = document.createElement("option");
          o.value = eff;
          o.textContent = eff;
          effortSelect.appendChild(o);
        }
        effortSelect.value = slot.effort;
        effortSelect.addEventListener("change", function() {
          slot.effort = effortSelect.value;
        });
        row.appendChild(effortSelect);
      } else {
        slot.effort = null;
      }

      const sliderWrap = document.createElement("div");
      sliderWrap.className = isAskAll ? "slot-slider-wrap hidden" : "slot-slider-wrap";
      const rangeInput = document.createElement("input");
      rangeInput.type = "range";
      rangeInput.min = "0";
      rangeInput.max = "100";
      rangeInput.step = "1";
      rangeInput.className = "slot-range";
      rangeInput.setAttribute("aria-label", "Percent");
      rangeInput.value = Number.isInteger(slot.percent) ? String(slot.percent) : "0";

      const numInput = document.createElement("input");
      numInput.type = "number";
      numInput.min = "0";
      numInput.max = "100";
      numInput.step = "1";
      numInput.className = "slot-num";
      numInput.setAttribute("aria-label", "Percent value");
      numInput.value = Number.isInteger(slot.percent) ? String(slot.percent) : "";

      rangeInput.addEventListener("input", function() {
        const val = parseInt(rangeInput.value, 10);
        slot.percent = val;
        numInput.value = String(val);
        updateTotals();
      });
      numInput.addEventListener("input", function() {
        const raw = numInput.value.trim();
        if (raw === "") {
          slot.percent = NaN;
        } else {
          const val = Number(raw);
          slot.percent = Number.isInteger(val) ? val : NaN;
          if (Number.isInteger(val) && val >= 0 && val <= 100) {
            rangeInput.value = String(val);
          }
        }
        updateTotals();
      });
      sliderWrap.appendChild(rangeInput);
      sliderWrap.appendChild(numInput);
      row.appendChild(sliderWrap);

      const shareSpan = document.createElement("span");
      shareSpan.className = "slot-share";
      const count = Number(shareMap[slot.id] || 0);
      if (shareSum > 0) {
        shareSpan.textContent = "Last 7d: " + count + " (" + Math.round((count / shareSum) * 100) + "%)";
      } else {
        shareSpan.textContent = "Last 7d: 0";
      }
      row.appendChild(shareSpan);

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "small";
      removeBtn.textContent = "Remove";
      removeBtn.addEventListener("click", function() {
        slots.splice(idx, 1);
        renderEditors();
      });
      row.appendChild(removeBtn);

      list.appendChild(row);
    });
    container.appendChild(list);

    const actions = document.createElement("div");
    actions.className = "host-actions";
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "small";
    addBtn.textContent = "Add slot";
    addBtn.disabled = isAskAll && slots.length >= 3;
    addBtn.addEventListener("click", function() {
      if (isAskAll && slots.length >= 3) return;
      const choices = choiceValues(lane, cfg.host);
      if (choices.length === 0) return;
      let picked = choices[0];
      if (isAskAll) {
        const used = new Set(slots.map(slotValue));
        const unused = choices.find(function(c) { return !used.has(c); });
        if (unused) picked = unused;
      }
      const currentTotal = slots.reduce(function(acc, s) {
        return acc + (Number.isInteger(s.percent) ? s.percent : 0);
      }, 0);
      const remainder = currentTotal < 100 ? (100 - currentTotal) : 0;
      slots.push(makeSlot(lane, picked, { percent: remainder }, slots, slots.length));
      renderEditors();
    });
    actions.appendChild(addBtn);
    container.appendChild(actions);

    lists.push({ slots: slots, badge: badge, mode: cfg.mode || "split" });
  }

  function hostCard(parent) {
    const card = document.createElement("div");
    card.className = "host-card";
    parent.appendChild(card);
    return card;
  }

  function renderEditors() {
    lists = [];
    renderedOptions = JSON.stringify(appState.options);
    const shares = appState.shares || {};
    const hosts = appState.options.hosts;

    const labourBox = document.getElementById("hosts-container");
    labourBox.textContent = "";
    for (const host of hosts) {
      const slots = draftSettings.labour_mix.hosts[host] || (draftSettings.labour_mix.hosts[host] = []);
      renderSlotList(hostCard(labourBox), slots, {
        lane: "labour",
        host: host,
        title: HOST_LABELS[host] || host,
        shares: (shares.labour || {})[host]
      });
    }

    const reviewBox = document.getElementById("review-container");
    reviewBox.textContent = "";
    for (const host of hosts) {
      const slots = draftSettings.review_mix.hosts[host] || (draftSettings.review_mix.hosts[host] = []);
      renderSlotList(hostCard(reviewBox), slots, {
        lane: "review",
        host: host,
        title: HOST_LABELS[host] || host,
        shares: (shares.review || {})[host],
        mode: getReviewMode(host),
        onModeChange: function(nextMode) {
          setReviewMode(host, nextMode);
        },
        askAllHint: "Every model here reviews each piece of work."
      });
    }

    const decBox = document.getElementById("decision-container");
    decBox.textContent = "";
    for (const pair of COMPLEXITIES) {
      const key = pair[0];
      const tier = draftSettings.decision[key];
      const card = hostCard(decBox);
      const h = document.createElement("h2");
      h.textContent = pair[1];
      card.appendChild(h);
      for (const stage of [["evaluator", "evaluators", "Evaluator"], ["verdict", "verdicts", "Final verdict"]]) {
        const wrap = document.createElement("div");
        wrap.className = "stage-block";
        card.appendChild(wrap);
        renderSlotList(wrap, tier[stage[1]], {
          lane: stage[0],
          host: "",
          title: stage[2],
          shares: (shares.decision || {})[key + ":" + stage[0]],
          mode: stage[0] === "evaluator" ? getEvaluatorMode(key) : null,
          onModeChange: stage[0] === "evaluator" ? function(nextMode) {
            setEvaluatorMode(key, nextMode);
          } : null,
          askAllHint: stage[0] === "evaluator"
            ? "Every evaluator here answers each decision; the final verdict reads them all."
            : ""
        });
      }
    }
    updateTotals();
  }

  function renderExpensiveModels() {
    const container = document.getElementById("expensive-container");
    container.textContent = "";
    const usage = appState.expensive_usage || {};
    for (const model of ["neon", "carbon"]) {
      const entry = draftSettings.expensive_models[model];
      const box = document.createElement("div");
      box.className = "exp-box";

      const title = document.createElement("h3");
      title.textContent = model === "neon" ? "Gemini Neon" : "Gemini Carbon";
      box.appendChild(title);

      const allowLabel = document.createElement("label");
      allowLabel.className = "toggle-label";
      const allowCb = document.createElement("input");
      allowCb.type = "checkbox";
      allowCb.checked = Boolean(entry.allowed);
      allowCb.addEventListener("change", function() {
        entry.allowed = allowCb.checked;
      });
      const allowSpan = document.createElement("span");
      allowSpan.textContent = "Allowed";
      allowLabel.appendChild(allowCb);
      allowLabel.appendChild(allowSpan);
      box.appendChild(allowLabel);

      const capField = document.createElement("div");
      capField.className = "field";
      const capLabel = document.createElement("label");
      capLabel.textContent = "Weekly cap";
      const capInput = document.createElement("input");
      capInput.type = "number";
      capInput.min = "0";
      capInput.max = "10000";
      capInput.step = "1";
      capInput.placeholder = "None";
      capInput.value = entry.weekly_cap === null || entry.weekly_cap === undefined ? "" : String(entry.weekly_cap);
      capInput.addEventListener("input", function() {
        const raw = capInput.value.trim();
        if (raw === "") {
          entry.weekly_cap = null;
        } else {
          const parsed = Number(raw);
          entry.weekly_cap = Number.isInteger(parsed) ? parsed : raw;
        }
      });
      capField.appendChild(capLabel);
      capField.appendChild(capInput);
      const capHint = document.createElement("div");
      capHint.className = "meta";
      capHint.textContent = "blank = no limit, 0 = blocked";
      capField.appendChild(capHint);
      box.appendChild(capField);

      const usedDiv = document.createElement("div");
      usedDiv.className = "meta";
      usedDiv.textContent = String(usage[model] || 0) + " used this week";
      box.appendChild(usedDiv);

      container.appendChild(box);
    }
  }

  function refetchState() {
    return apiFetch("/api/state");
  }

  function renderMovedNotice() {
    const el = document.getElementById("moved-notice");
    if (!el) return;
    const moved = (appState && Array.isArray(appState.moved)) ? appState.moved : [];
    const parts = moved.map(function(entry) { return entry.text; }).filter(Boolean);
    if (parts.length === 0) {
      el.textContent = "";
      el.className = "fixed-note hidden";
      return;
    }
    el.textContent = "New version picked: " + parts.join(", ");
    el.className = "fixed-note";
  }

  function clearOptionsRefreshTimer() {
    if (optionsRefreshTimer !== null) {
      if (typeof window.clearTimeout === "function") {
        window.clearTimeout(optionsRefreshTimer);
      }
      optionsRefreshTimer = null;
    }
  }

  function applyRefreshedOptions(nextState) {
    if (!appState || !nextState) return;
    if (nextState.options) {
      appState.options = nextState.options;
    }
    appState.moved = Array.isArray(nextState.moved) ? nextState.moved : [];
    appState.discovery_pending = Boolean(nextState.discovery_pending);
    // Redrawing closes an open dropdown, so only redraw when the options changed.
    if (JSON.stringify(appState.options) !== renderedOptions) renderEditors();
    renderMovedNotice();
  }

  async function refreshOptionsState() {
    if (!authToken || !appState) return false;
    const res = await refetchState();
    if (res.ok && res.data && appState) {
      applyRefreshedOptions(res.data);
      return true;
    }
    return false;
  }

  function scheduleOptionsRefresh() {
    clearOptionsRefreshTimer();
    if (!authToken || !appState) return;
    const pollingDiscovery = Boolean(appState.discovery_pending) && discoveryPollCount < DISCOVERY_POLL_MAX;
    const delayMs = pollingDiscovery ? DISCOVERY_POLL_MS : OPTIONS_REFRESH_MS;
    optionsRefreshTimer = window.setTimeout(async function() {
      optionsRefreshTimer = null;
      if (pollingDiscovery) discoveryPollCount += 1;
      try {
        await refreshOptionsState();
      } catch (_err) {
        // Keep refresh loop alive across transient errors.
      }
      scheduleOptionsRefresh();
    }, delayMs);
  }

  function renderAll() {
    if (!appState) return;
    draftSettings = deepClone(appState.settings);
    const meta = document.getElementById("header-meta");
    const statusText = appState.configured ? "Revision " + appState.revision : "Using defaults (not yet saved)";
    meta.textContent = "v" + appState.version + " · " + statusText;

    document.getElementById("labour-enabled").checked = Boolean(draftSettings.labour_mix.enabled);
    document.getElementById("dec-fable").value = draftSettings.decision.fable;
    renderEditors();
    renderExpensiveModels();
    renderMovedNotice();
  }

  async function loadState() {
    if (!authToken) {
      const banner = document.getElementById("token-banner");
      banner.textContent = "Missing dashboard token. Open the URL printed by agent-switchboard dashboard.";
      banner.className = "status status-err";
      return;
    }
    const res = await apiFetch("/api/state");
    if (!res.ok || !res.data) {
      const banner = document.getElementById("token-banner");
      banner.textContent = "Unable to load settings (HTTP " + res.status + ").";
      banner.className = "status status-err";
      return;
    }
    document.getElementById("token-banner").className = "status hidden";
    document.getElementById("reload-state-btn").className = "hidden";
    appState = res.data;
    discoveryPollCount = 0;
    renderAll();
    scheduleOptionsRefresh();
  }

  document.getElementById("labour-enabled").addEventListener("change", function(ev) {
    if (draftSettings) draftSettings.labour_mix.enabled = ev.target.checked;
  });
  document.getElementById("dec-fable").addEventListener("change", function(ev) {
    if (draftSettings) draftSettings.decision.fable = ev.target.value;
  });

  document.getElementById("reload-state-btn").addEventListener("click", function() {
    clearStatus(document.getElementById("settings-status"));
    loadState();
  });

  document.getElementById("save-settings-btn").addEventListener("click", async function() {
    if (!appState || !draftSettings || document.getElementById("save-settings-btn").disabled) return;
    const statusEl = document.getElementById("settings-status");
    clearStatus(statusEl);
    const res = await apiFetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        expected_revision: appState.revision,
        settings: draftSettings
      })
    });
    if (res.ok && res.data && res.data.state) {
      appState = res.data.state;
      document.getElementById("reload-state-btn").className = "hidden";
      discoveryPollCount = 0;
      renderAll();
      scheduleOptionsRefresh();
      showStatus(statusEl, true, ["Saved - applies on the next job"]);
    } else if (res.status === 409) {
      document.getElementById("reload-state-btn").className = "";
      showStatus(statusEl, false, ["Changed elsewhere - reload"]);
    } else if (res.data && Array.isArray(res.data.errors)) {
      showStatus(statusEl, false, res.data.errors);
    } else {
      showStatus(statusEl, false, ["Save failed (HTTP " + res.status + ")"]);
    }
  });

  function sendHeartbeat() {
    if (!authToken) return;
    apiFetch("/api/heartbeat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    }).catch(function() {});
  }

  sendHeartbeat();
  window.setInterval(sendHeartbeat, 30000);
  loadState();
})();
</script>
</body>
</html>
"""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


_ANTIGRAVITY_EFFORT_SUFFIX_RE = re.compile(
    r"-(?:minimal|low|medium|high|xhigh|max)$", re.IGNORECASE
)
_GEMINI_FAMILY_SLUG_RE = re.compile(
    r"^gemini-(\d+(?:\.\d+)*)-([a-z]+)$", re.IGNORECASE
)

_CODEX_DISCOVERY_LOCK = threading.Lock()
_CODEX_DISCOVERY_TTL_SECONDS = 600.0
_CODEX_DISCOVERY_STARTED = False
_CODEX_DISCOVERY_ACTIVE = False
_CODEX_DISCOVERY_FINISHED_AT: float | None = None
_CODEX_DISCOVERY_MODELS: list[dict[str, Any]] = []
_CODEX_DISCOVERY_THREAD: threading.Thread | None = None

_CODEX_DEFAULT_FAMILIES = ("astra", "sol", "luna")
_TIER_LABEL_SUFFIX = {
    "frontier": " - top tier",
    "workhorse": " - workhorse",
    "reader": " - light",
}
_TIER_SORT_RANK = {
    "frontier": 0,
    "workhorse": 1,
    "reader": 2,
    None: 3,
}
_CLAUDE_LANE_ALLOWED = {
    "labour": owner_settings.VALID_CLAUDE_LABOUR_MODELS,
    "review": owner_settings.VALID_CLAUDE_LABOUR_MODELS,
    "evaluator": owner_settings.VALID_EVALUATOR_CLAUDE_MODELS,
    "verdict": owner_settings.VALID_VERDICT_CLAUDE_MODELS,
}


def _reset_codex_discovery_for_tests() -> None:
    """Reset process-wide Codex discovery state (for tests only)."""
    global _CODEX_DISCOVERY_STARTED, _CODEX_DISCOVERY_ACTIVE
    global _CODEX_DISCOVERY_FINISHED_AT, _CODEX_DISCOVERY_MODELS, _CODEX_DISCOVERY_THREAD
    with _CODEX_DISCOVERY_LOCK:
        _CODEX_DISCOVERY_STARTED = False
        _CODEX_DISCOVERY_ACTIVE = False
        _CODEX_DISCOVERY_FINISHED_AT = None
        _CODEX_DISCOVERY_MODELS = []
        _CODEX_DISCOVERY_THREAD = None


def _format_version(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def _family_display(family: str) -> str:
    low = family.strip().lower()
    if low == "gpt":
        return "GPT"
    return low.capitalize()


def _known_head_label(
    family: str,
    head_rel: model_releases.Release,
    entry: dict[str, Any] | None = None,
) -> str:
    tier = model_roles.family_tier(family, entry)
    suffix = _TIER_LABEL_SUFFIX.get(tier, "")
    return f"{_family_display(family)} (newest: {_format_version(head_rel.version)}){suffix}"


def _older_version_label(parsed: model_releases.Release) -> str:
    fam = _family_display(parsed.family)
    return f"{fam} {_format_version(parsed.version)} - until a newer {fam}"


def _is_visible_entry(entry: dict[str, Any]) -> bool:
    vis = entry.get("visibility")
    return vis is None or str(vis).strip().lower() == "list"


def _order_efforts(efforts: Any) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for raw in efforts:
        item = str(raw or "").strip().lower()
        if item and item not in seen:
            seen.add(item)
            unique.append(item)
    return sorted(
        unique, key=lambda e: (_EFFORT_RANK.get(e, len(_EFFORT_ORDER)), unique.index(e))
    )


def _extract_effort_metadata(
    item: dict[str, Any],
) -> tuple[list[str] | None, str | None]:
    raw_levels: Any = None
    has_levels_field = False
    for field in ("supported_reasoning_levels", "supported_efforts", "efforts"):
        if field in item:
            raw_levels = item.get(field)
            if raw_levels is not None:
                has_levels_field = True
                break
    efforts: list[str] | None = None
    if has_levels_field and isinstance(raw_levels, list):
        if len(raw_levels) == 0:
            efforts = []
        else:
            tokens: list[str] = []
            for entry in raw_levels:
                if isinstance(entry, dict):
                    tok = entry.get("effort") or entry.get("level") or entry.get("id")
                elif isinstance(entry, str):
                    tok = entry
                else:
                    tok = None
                if isinstance(tok, str) and tok.strip():
                    tokens.append(tok.strip().lower())
            if tokens:
                efforts = _order_efforts(tokens)

    default_effort: str | None = None
    for field in ("default_reasoning_level", "default_effort"):
        raw_default = item.get(field)
        if isinstance(raw_default, str) and raw_default.strip():
            default_effort = raw_default.strip().lower()
            break
    return efforts, default_effort


def _pick_codex_family_entry(
    entries: list[dict[str, Any]], family: str
) -> dict[str, Any] | None:
    live_best: tuple[tuple[int, ...], dict[str, Any]] | None = None
    static_best: tuple[tuple[int, ...], dict[str, Any]] | None = None
    for entry in entries:
        if not _is_visible_entry(entry):
            continue
        parsed = model_releases.parse("codex", entry["id"])
        if parsed is None or parsed.family != family:
            continue
        ver = parsed.version
        if entry.get("source") == "static":
            if static_best is None or ver > static_best[0]:
                static_best = (ver, entry)
        else:
            if live_best is None or ver > live_best[0]:
                live_best = (ver, entry)
    if live_best is not None:
        return live_best[1]
    return static_best[1] if static_best is not None else None


def _load_claude_catalog() -> tuple[
    dict[str, tuple[list[str] | None, str | None]],
    list[dict[str, Any]],
]:
    """Return (effort_meta_by_lower_id, valid_entries) from discover_claude_models()."""
    try:
        import agent_broker_mcp

        raw = agent_broker_mcp.discover_claude_models()
    except Exception:
        return {}, []
    out: dict[str, tuple[list[str] | None, str | None]] = {}
    entries: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out, entries
    for item in raw:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        entries.append(item)
        efforts, default_effort = _extract_effort_metadata(item)
        keys = [model_id.lower()]
        parsed = model_releases.parse("claude", model_id)
        if parsed is not None and parsed.model_id not in keys:
            keys.append(parsed.model_id)
        for key in keys:
            if key not in out or efforts is not None or default_effort is not None:
                prev_efforts, prev_default = out.get(key, (None, None))
                out[key] = (
                    efforts if efforts is not None else prev_efforts,
                    default_effort if default_effort is not None else prev_default,
                )
    return out, entries


def _load_claude_model_metadata() -> dict[str, tuple[list[str] | None, str | None]]:
    """Return {lower_model_id: (ordered_efforts_or_None, default_effort_or_None)}."""
    return _load_claude_catalog()[0]


def _parse_discovered_codex_entries(raw: Any) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    by_lower: dict[str, int] = {}
    reserved = {"luna", "sol", "astra"}
    if not isinstance(raw, list):
        return parsed
    for item in raw:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        key = model_id.lower()
        if key in reserved:
            continue
        display = str(item.get("display") or model_id).strip() or model_id
        efforts, default_effort = _extract_effort_metadata(item)
        entry = {
            "id": model_id,
            "display": display,
            "source": str(item.get("source") or "").strip().lower(),
            "visibility": item.get("visibility"),
            "efforts": efforts,
            "default_effort": default_effort,
            "raw": dict(item),
        }
        if key not in by_lower:
            by_lower[key] = len(parsed)
            parsed.append(entry)
        elif (
            parsed[by_lower[key]]["source"] == "static"
            and entry["source"] not in ("", "static")
        ):
            parsed[by_lower[key]] = entry
    return parsed


def _discover_codex_models_worker() -> None:
    global _CODEX_DISCOVERY_MODELS, _CODEX_DISCOVERY_ACTIVE, _CODEX_DISCOVERY_FINISHED_AT
    try:
        import agent_broker_mcp

        raw = agent_broker_mcp.discover_codex_models()
        parsed = _parse_discovered_codex_entries(raw)
        if parsed:
            with _CODEX_DISCOVERY_LOCK:
                had_live = any(e.get("source") != "static" for e in _CODEX_DISCOVERY_MODELS)
                has_live = any(e.get("source") != "static" for e in parsed)
                if has_live or not had_live:
                    _CODEX_DISCOVERY_MODELS = parsed
    except Exception:  # keep the previous list
        pass
    finally:
        with _CODEX_DISCOVERY_LOCK:
            _CODEX_DISCOVERY_ACTIVE = False
            _CODEX_DISCOVERY_FINISHED_AT = time.monotonic()


def _start_codex_discovery(*, only_if_stale: bool = False) -> None:
    """Start live Codex model discovery in a single background thread when needed."""
    global _CODEX_DISCOVERY_STARTED, _CODEX_DISCOVERY_ACTIVE
    global _CODEX_DISCOVERY_FINISHED_AT, _CODEX_DISCOVERY_THREAD
    now = time.monotonic()
    with _CODEX_DISCOVERY_LOCK:
        if _CODEX_DISCOVERY_ACTIVE:
            return
        if _CODEX_DISCOVERY_FINISHED_AT is not None:
            if (now - _CODEX_DISCOVERY_FINISHED_AT) <= _CODEX_DISCOVERY_TTL_SECONDS:
                return
        elif only_if_stale or _CODEX_DISCOVERY_STARTED:
            return
        _CODEX_DISCOVERY_STARTED = True
        _CODEX_DISCOVERY_ACTIVE = True
        thread = threading.Thread(
            target=_discover_codex_models_worker,
            name="codex-model-discovery",
            daemon=True,
        )
        _CODEX_DISCOVERY_THREAD = thread
    try:
        thread.start()
    except Exception:
        with _CODEX_DISCOVERY_LOCK:
            _CODEX_DISCOVERY_ACTIVE = False
            _CODEX_DISCOVERY_FINISHED_AT = time.monotonic()


def _parse_antigravity_catalog_full(
    home: Path,
) -> tuple[
    list[str],
    set[str],
    dict[str, set[str]],
    dict[str, model_releases.Release],
    dict[str, set[str]],
]:
    models = ["hydrogen", "flash"]
    seen_lower: set[str] = {"hydrogen", "flash"}
    families: set[str] = {"hydrogen", "flash", "neon", "carbon"}
    efforts_by_key: dict[str, set[str]] = {}
    gemini_bases: dict[str, model_releases.Release] = {}
    base_efforts_by_key: dict[str, set[str]] = {}
    catalog_path = home / "antigravity-models.json"
    slugs: list[Any] = []
    try:
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
        main_slugs = data.get("slugs") if isinstance(data, dict) else None
        if isinstance(main_slugs, list):
            slugs.extend(main_slugs)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    for slug in slugs:
        if not isinstance(slug, str):
            continue
        item = slug.strip()
        if not item or not owner_settings.MODEL_RE.fullmatch(item):
            continue
        suffix_match = _ANTIGRAVITY_EFFORT_SUFFIX_RE.search(item)
        suffix = suffix_match.group(0)[1:].lower() if suffix_match else None
        base = item[: suffix_match.start()].strip() if suffix_match else item
        if not base:
            continue
        family_match = _GEMINI_FAMILY_SLUG_RE.fullmatch(base)
        if family_match:
            candidate = family_match.group(2).lower()
            families.add(candidate)
            parsed_ag = model_releases.parse("antigravity", base)
            if parsed_ag is not None:
                gemini_bases.setdefault(parsed_ag.model_id, parsed_ag)
                if suffix is not None:
                    base_efforts_by_key.setdefault(parsed_ag.model_id, set()).add(suffix)
        else:
            candidate = base
        key = candidate.lower()
        bucket = efforts_by_key.setdefault(key, set())
        if suffix is not None:
            bucket.add(suffix)
        if key not in seen_lower:
            seen_lower.add(key)
            models.append(candidate)
    return models, families, efforts_by_key, gemini_bases, base_efforts_by_key


def _parse_antigravity_catalog_details(
    home: Path,
) -> tuple[list[str], set[str], dict[str, set[str]]]:
    models, families, efforts_by_key, _bases, _base_efforts = (
        _parse_antigravity_catalog_full(home)
    )
    return models, families, efforts_by_key


def _parse_antigravity_catalog(home: Path) -> tuple[list[str], set[str]]:
    models, families, _efforts = _parse_antigravity_catalog_details(home)
    return models, families


def _cached_antigravity_models(home: Path) -> list[str]:
    return _parse_antigravity_catalog(home)[0]


def _render_page(nonce: str) -> str:
    return _PAGE_HTML.replace(_NONCE_PLACEHOLDER, nonce)


def _csp_header(nonce: str) -> str:
    return (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        f"style-src 'nonce-{nonce}'; "
        "connect-src 'self'; "
        "img-src data:; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "frame-ancestors 'none'"
    )


def _effective_settings_and_moved(
    loaded: dict[str, Any] | None,
    defaults: dict[str, Any],
    releases: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    if loaded is None:
        return copy.deepcopy(defaults), []
    current = model_releases.effective_settings(loaded, releases) or copy.deepcopy(defaults)
    moved: list[dict[str, str]] = []
    seen_moved: set[tuple[str, str, str]] = set()
    for (_old_path, old_slot), (_eff_path, eff_slot) in zip(
        model_releases.iter_slots(loaded),
        model_releases.iter_slots(current),
    ):
        agent = old_slot.get("agent")
        model = old_slot.get("model")
        if not isinstance(agent, str) or not isinstance(model, str):
            continue
        agent_key = agent.strip().lower()
        if agent_key not in ("codex", "claude", "antigravity"):
            continue
        old_parsed = model_releases.parse(agent_key, model)
        if old_parsed is None:
            continue
        res = model_releases.resolve(
            agent_key, model, old_slot.get("pinned_over"), releases
        )
        if res.expired:
            fam_head = model_releases.head(
                releases, old_parsed.vendor, old_parsed.family
            )
            to_id = (
                fam_head.model_id
                if fam_head is not None
                else str(eff_slot.get("model") or "")
            )
            dedup_key = (agent_key, old_parsed.model_id, to_id)
            if dedup_key not in seen_moved:
                seen_moved.add(dedup_key)
                new_parsed = model_releases.parse(agent_key, to_id)
                new_text = _format_version(new_parsed.version) if new_parsed else to_id
                moved.append({
                    "from": old_parsed.model_id,
                    "to": to_id,
                    "text": f"{_family_display(old_parsed.family)} "
                    f"{_format_version(old_parsed.version)} -> {new_text}",
                })

    for _path, slot in model_releases.iter_slots(current):
        agent = slot.get("agent")
        model = slot.get("model")
        if not isinstance(agent, str) or not isinstance(model, str):
            continue
        agent_key = agent.strip().lower()
        if agent_key not in ("codex", "claude", "antigravity"):
            continue
        parsed = model_releases.parse(agent_key, model)
        if parsed is None:
            continue
        fam_head = model_releases.head(releases, parsed.vendor, parsed.family)
        if fam_head is None or parsed.version != fam_head.version:
            continue
        if not model_releases.is_family_word(agent_key, parsed.family):
            continue
        if agent_key == "codex" and not owner_settings._is_valid_codex_model(
            parsed.family
        ):
            continue
        slot["model"] = parsed.family
        slot.pop("pinned_over", None)

    return current, moved


def _selected_models_by_lane(
    current: dict[str, Any], target_agent: str
) -> dict[str, list[str]]:
    selected: dict[str, list[str]] = {
        lane: [] for lane in ("labour", "review", "evaluator", "verdict")
    }
    seen: dict[str, set[str]] = {lane: set() for lane in selected}
    for path, slot in model_releases.iter_slots(current):
        if str(slot.get("agent") or "").strip().lower() != target_agent:
            continue
        model = slot.get("model")
        if not isinstance(model, str) or not model.strip():
            continue
        if path[0] == "labour_mix":
            lane = "labour"
        elif path[0] == "review_mix":
            lane = "review"
        elif path[0] == "decision" and len(path) >= 3:
            lane = "evaluator" if path[2] == "evaluators" else "verdict"
        else:
            continue
        cleaned = model.strip()
        low = cleaned.lower()
        if low not in seen[lane]:
            seen[lane].add(low)
            selected[lane].append(cleaned)
    return selected


def build_state(home: str | Path | None = None) -> dict[str, Any]:
    """Assemble the full dashboard state JSON payload."""
    _start_codex_discovery(only_if_stale=True)
    resolved_home = owner_settings._resolve_home(home)
    settings_path = resolved_home / owner_settings.SETTINGS_FILE
    loaded = owner_settings.load(resolved_home)
    defaults = owner_settings.default_settings()
    releases = model_releases.load_releases(resolved_home)
    current, moved = _effective_settings_and_moved(loaded, defaults, releases)

    (
        catalog,
        gemini_families,
        ag_efforts_seen,
        ag_gemini_bases,
        ag_base_efforts_seen,
    ) = _parse_antigravity_catalog_full(resolved_home)
    ag_older: list[model_releases.Release] = []
    for parsed_ag in ag_gemini_bases.values():
        fam_head = model_releases.head(releases, "antigravity", parsed_ag.family)
        if fam_head is not None and parsed_ag.version < fam_head.version:
            ag_older.append(parsed_ag)
    ag_older.sort(key=lambda r: (r.family, r.model_id))
    ag_older.sort(
        key=lambda r: (
            r.version,
            -_TIER_SORT_RANK.get(model_roles.family_tier(r.family), 3),
        ),
        reverse=True,
    )

    labour_models = [
        m for m in catalog if not any(w in m.lower() for w in ("neon", "carbon", "astra"))
    ]
    labour_models.extend(
        r.model_id
        for r in ag_older
        if owner_settings.MODEL_RE.fullmatch(r.model_id)
        and not any(w in r.model_id.lower() for w in ("carbon", "neon", "astra"))
    )
    review_models = [m for m in catalog if not any(w in m.lower() for w in ("carbon", "astra"))]
    if "neon" not in review_models:
        review_models.append("neon")
    review_models.extend(
        r.model_id
        for r in ag_older
        if owner_settings.MODEL_RE.fullmatch(r.model_id)
        and not any(w in r.model_id.lower() for w in ("carbon", "astra"))
    )
    models = copy.deepcopy(
        {k: _OPTIONS_BASE[k] for k in ("labour", "review", "evaluator", "verdict")}
    )
    models["labour"]["antigravity"] = labour_models
    models["review"]["antigravity"] = review_models
    models["evaluator"]["antigravity"] = list(_OPTIONS_BASE["evaluator"]["antigravity"]) + [
        r.model_id
        for r in ag_older
        if owner_settings._is_valid_antigravity_evaluator_model(r.model_id)
    ]

    labels = dict(_LABELS)
    native_labels = copy.deepcopy(_NATIVE_LABELS_PER_HOST)
    for name in catalog + review_models + ["neon", "carbon"]:
        low = name.lower()
        if low in gemini_families:
            fam_head = model_releases.head(releases, "antigravity", low)
            if fam_head is not None:
                labels[f"antigravity:{name}"] = _known_head_label(low, fam_head)
            else:
                labels.setdefault(
                    f"antigravity:{name}", f"Gemini {name.capitalize()} (newest)"
                )
        else:
            labels.setdefault(f"antigravity:{name}", f"{name} (via Antigravity)")
    for parsed_ag in ag_older:
        labels[f"antigravity:{parsed_ag.model_id}"] = _older_version_label(parsed_ag)

    with _CODEX_DISCOVERY_LOCK:
        discovered_codex = list(_CODEX_DISCOVERY_MODELS)
        discovery_pending = _CODEX_DISCOVERY_ACTIVE and not _CODEX_DISCOVERY_MODELS

    codex_by_lower = {entry["id"].lower(): entry for entry in discovered_codex}
    live_visible_codex = [
        entry
        for entry in discovered_codex
        if entry.get("source") != "static" and _is_visible_entry(entry)
    ]
    codex_family_best: dict[str, tuple[tuple[int, ...], dict[str, Any]]] = {}
    codex_older: list[tuple[model_releases.Release, dict[str, Any]]] = []
    for entry in live_visible_codex:
        parsed_cx = model_releases.parse("codex", entry["id"])
        if parsed_cx is None:
            continue
        fam = parsed_cx.family
        if owner_settings._is_valid_codex_model(fam):
            prev = codex_family_best.get(fam)
            if prev is None or parsed_cx.version > prev[0]:
                codex_family_best[fam] = (parsed_cx.version, entry)
        fam_head = model_releases.head(releases, "codex", fam)
        if (
            fam_head is not None
            and parsed_cx.version < fam_head.version
            and owner_settings._is_valid_codex_model(entry["id"])
        ):
            codex_older.append((parsed_cx, entry))

    if codex_family_best:
        codex_families = sorted(
            codex_family_best.keys(),
            key=lambda fam: (
                _TIER_SORT_RANK.get(
                    model_roles.family_tier(
                        fam, codex_family_best[fam][1].get("raw") or codex_family_best[fam][1]
                    ),
                    3,
                ),
                fam,
            ),
        )
    else:
        codex_families = list(_CODEX_DEFAULT_FAMILIES)

    codex_older.sort(key=lambda item: (item[0].family, item[1]["id"].lower()))
    codex_older.sort(
        key=lambda item: (
            item[0].version,
            -_TIER_SORT_RANK.get(
                model_roles.family_tier(
                    item[0].family, item[1].get("raw") or item[1]
                ),
                3,
            ),
        ),
        reverse=True,
    )
    base_codex_models = list(codex_families) + [entry["id"] for _, entry in codex_older]
    selected_codex = _selected_models_by_lane(current, "codex")
    for lane in ("labour", "review", "evaluator", "verdict"):
        lane_models = list(base_codex_models)
        seen_lane = {m.lower() for m in lane_models}
        for sel in selected_codex[lane]:
            if sel.lower() not in seen_lane:
                seen_lane.add(sel.lower())
                lane_models.append(sel)
        models[lane]["codex"] = lane_models

    for fam in set(codex_families) | set(_CODEX_DEFAULT_FAMILIES):
        fam_head = model_releases.head(releases, "codex", fam)
        if fam_head is not None:
            fam_entry = _pick_codex_family_entry(discovered_codex, fam)
            raw_entry = (fam_entry.get("raw") or fam_entry) if fam_entry else None
            labels[f"codex:{fam}"] = _known_head_label(fam, fam_head, raw_entry)
        else:
            labels.setdefault(f"codex:{fam}", f"Codex {_family_display(fam)} (newest)")
    for parsed_cx, entry in codex_older:
        labels[f"codex:{entry['id']}"] = _older_version_label(parsed_cx)
    for lane in ("labour", "review", "evaluator", "verdict"):
        for mid in models[lane]["codex"]:
            if f"codex:{mid}" in labels:
                continue
            parsed_cx = model_releases.parse("codex", mid)
            if parsed_cx is None:
                continue
            fam_head = model_releases.head(releases, "codex", parsed_cx.family)
            if fam_head is not None and parsed_cx.version < fam_head.version:
                labels[f"codex:{mid}"] = _older_version_label(parsed_cx)
    for entry in discovered_codex:
        mid = entry["id"]
        parsed_cx = model_releases.parse("codex", mid)
        fam_head = (
            model_releases.head(releases, "codex", parsed_cx.family)
            if parsed_cx is not None
            else None
        )
        if parsed_cx is not None and fam_head is not None and parsed_cx.version < fam_head.version:
            labels.setdefault(f"codex:{mid}", _older_version_label(parsed_cx))
        else:
            labels.setdefault(f"codex:{mid}", entry["display"])

    claude_meta, claude_entries = _load_claude_catalog()
    claude_older_by_family: dict[str, dict[str, model_releases.Release]] = {}
    for item in claude_entries:
        if str(item.get("source") or "").strip().lower() != "claude-cli":
            continue
        parsed_cl = model_releases.parse("claude", str(item.get("id") or ""))
        if parsed_cl is None:
            continue
        fam_head = model_releases.head(releases, "claude", parsed_cl.family)
        if fam_head is None or parsed_cl.version >= fam_head.version:
            continue
        claude_older_by_family.setdefault(parsed_cl.family, {}).setdefault(
            parsed_cl.model_id, parsed_cl
        )
    claude_top_by_family: dict[str, list[model_releases.Release]] = {}
    for fam, by_id in claude_older_by_family.items():
        ordered = sorted(
            by_id.values(),
            key=lambda r: (r.version, r.model_id),
            reverse=True,
        )
        claude_top_by_family[fam] = ordered[:4]

    claude_older_offered: list[model_releases.Release] = []
    for lane in ("labour", "review", "evaluator", "verdict"):
        base_aliases = list(_OPTIONS_BASE[lane]["claude"])
        allowed = _CLAUDE_LANE_ALLOWED[lane]
        lane_claude = list(base_aliases)
        for fam in base_aliases:
            for rel in claude_top_by_family.get(fam, ()):
                if owner_settings._is_valid_claude_model(rel.model_id, allowed):
                    lane_claude.append(rel.model_id)
                    claude_older_offered.append(rel)
        models[lane]["claude"] = lane_claude

    for fam in ("haiku", "sonnet", "opus", "fable"):
        fam_head = model_releases.head(releases, "claude", fam)
        if fam_head is not None:
            labels[f"claude:{fam}"] = _known_head_label(fam, fam_head)
    for rel in claude_older_offered:
        labels[f"claude:{rel.model_id}"] = _older_version_label(rel)
    for fam in ("opus", "fable"):
        fam_head = model_releases.head(releases, "claude", fam)
        if fam_head is not None:
            text = (
                f"Claude {_family_display(fam)} "
                f"(newest: {_format_version(fam_head.version)}) (this host, native)"
            )
            native_labels["claude"][f"native:{fam}"] = text
            labels[f"native:{fam}"] = text

    efforts_by_model: dict[str, list[str]] = {}
    default_effort_by_model: dict[str, str] = {}

    ag_offered: list[str] = []
    for name in labour_models + review_models + models["evaluator"]["antigravity"]:
        if name not in ag_offered:
            ag_offered.append(name)
    for name in ag_offered:
        key_lower = name.lower()
        model_key = f"antigravity:{name}"
        parsed_ag = (
            model_releases.parse("antigravity", name)
            if _GEMINI_FAMILY_SLUG_RE.fullmatch(name)
            else None
        )
        if parsed_ag is not None:
            if key_lower in ag_base_efforts_seen:
                efforts = _order_efforts(ag_base_efforts_seen[key_lower])
            elif parsed_ag.family in ("neon", "carbon"):
                efforts = list(_EVALUATOR_ANTIGRAVITY_FALLBACK_EFFORTS)
            else:
                efforts = list(_OPTIONS_BASE["efforts"]["antigravity"])
            efforts_by_model[model_key] = efforts
            if parsed_ag.family == "neon" and "xhigh" in efforts:
                default_effort_by_model[model_key] = "xhigh"
            continue
        if key_lower in ag_efforts_seen:
            efforts = _order_efforts(ag_efforts_seen[key_lower])
        elif key_lower in ("neon", "carbon"):
            efforts = list(_EVALUATOR_ANTIGRAVITY_FALLBACK_EFFORTS)
        else:
            efforts = list(_OPTIONS_BASE["efforts"]["antigravity"])
        efforts_by_model[model_key] = efforts
        if key_lower == "neon" and "xhigh" in efforts:
            default_effort_by_model[model_key] = "xhigh"

    codex_family_keys = list(_CODEX_DEFAULT_FAMILIES)
    for fam in codex_families:
        if fam not in codex_family_keys:
            codex_family_keys.append(fam)
    for family in codex_family_keys:
        fam_entry = _pick_codex_family_entry(discovered_codex, family)
        fam_efforts = (
            list(fam_entry["efforts"])
            if fam_entry is not None and fam_entry["efforts"] is not None
            else list(_CODEX_UNKNOWN_EFFORTS)
        )
        efforts_by_model[f"codex:{family}"] = fam_efforts
        if (
            fam_entry is not None
            and fam_entry["default_effort"]
            and fam_entry["default_effort"] in fam_efforts
        ):
            default_effort_by_model[f"codex:{family}"] = fam_entry["default_effort"]
    for entry in discovered_codex:
        mid = entry["id"]
        model_key = f"codex:{mid}"
        efforts = (
            list(entry["efforts"])
            if entry["efforts"] is not None
            else list(_CODEX_UNKNOWN_EFFORTS)
        )
        efforts_by_model[model_key] = efforts
        if entry["default_effort"] and entry["default_effort"] in efforts:
            default_effort_by_model[model_key] = entry["default_effort"]
    for lane in ("labour", "review", "evaluator", "verdict"):
        for mid in models[lane]["codex"]:
            model_key = f"codex:{mid}"
            if model_key not in efforts_by_model:
                entry = codex_by_lower.get(mid.lower())
                efforts = (
                    list(entry["efforts"])
                    if entry is not None and entry["efforts"] is not None
                    else list(_CODEX_UNKNOWN_EFFORTS)
                )
                efforts_by_model[model_key] = efforts
                if (
                    entry is not None
                    and entry["default_effort"]
                    and entry["default_effort"] in efforts
                ):
                    default_effort_by_model[model_key] = entry["default_effort"]

    claude_offered: list[str] = []
    for lane in ("labour", "review", "evaluator", "verdict"):
        for name in models[lane]["claude"]:
            if name not in claude_offered:
                claude_offered.append(name)
    for name in claude_offered:
        model_key = f"claude:{name}"
        c_efforts, c_default = claude_meta.get(name.lower(), (None, None))
        efforts = (
            list(c_efforts)
            if c_efforts is not None
            else list(_OPTIONS_BASE["efforts"]["claude"])
        )
        efforts_by_model[model_key] = efforts
        if c_default and c_default in efforts:
            default_effort_by_model[model_key] = c_default

    native_offered: list[str] = []
    for lane in ("labour", "review"):
        for name in models[lane]["native"]:
            if name not in native_offered:
                native_offered.append(name)
        for host_list in _NATIVE_MODELS_PER_HOST[lane].values():
            for name in host_list:
                if name not in native_offered:
                    native_offered.append(name)
    for name in native_offered:
        efforts_by_model[f"native:{name}"] = []

    options = {
        "hosts": list(_OPTIONS_BASE["hosts"]),
        "antigravity_models": labour_models,
        "efforts": copy.deepcopy(_OPTIONS_BASE["efforts"]),
        "efforts_by_model": efforts_by_model,
        "default_effort_by_model": default_effort_by_model,
        "models": models,
        "labels": labels,
        "native_models": copy.deepcopy(_NATIVE_MODELS_PER_HOST),
        "native_labels": native_labels,
    }
    return {
        "version": BROKER_VERSION,
        "configured": settings_path.is_file(),
        "revision": current.get("revision", 0),
        "settings": current,
        "defaults": defaults,
        "moved": moved,
        "discovery_pending": discovery_pending,
        "options": options,
        "shares": {
            "labour": {
                host: labour_mix.shares(resolved_home, host, 7) for host in _HOSTS
            },
            "review": {
                host: labour_mix.shares(resolved_home, f"{host}:review", 7)
                for host in _HOSTS
            },
            "decision": {
                f"{c}:{stage}": labour_mix.shares(
                    resolved_home, f"decision:{c}:{stage}", 7
                )
                for c in _COMPLEXITIES
                for stage in ("evaluator", "verdict")
            },
        },
        "expensive_usage": {
            "neon": labour_mix.weekly_usage(resolved_home, "neon"),
            "carbon": labour_mix.weekly_usage(resolved_home, "carbon"),
        },
    }


class DashboardServer(ThreadingHTTPServer):
    """Loopback-only HTTP server carrying per-run token and CSP nonce."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        home: str | Path | None,
        token: str,
        port: int = 0,
    ) -> None:
        self.home = home
        self.token = token
        self.nonce = secrets.token_hex(16)
        self.csp_header = _csp_header(self.nonce)
        self.page_bytes = _render_page(self.nonce).encode("utf-8")
        now = time.monotonic()
        self.started_at = now
        self.last_api_activity = now
        self.last_heartbeat: float | None = None
        super().__init__(("127.0.0.1", port), _DashboardHandler)
        bound_port = self.server_address[1]
        self.allowed_hosts = frozenset(
            {f"127.0.0.1:{bound_port}", f"localhost:{bound_port}"}
        )
        self.allowed_origins = frozenset(
            {f"http://127.0.0.1:{bound_port}", f"http://localhost:{bound_port}"}
        )

    def touch_activity(self) -> None:
        self.last_api_activity = time.monotonic()

    def record_heartbeat(self) -> None:
        now = time.monotonic()
        self.last_heartbeat = now
        self.last_api_activity = now


class _DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_security_headers(self, *, csp: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if csp:
            self.send_header("Content-Security-Policy", self.server.csp_header)

    def _send_json(
        self, status: int, payload: Any, *, close: bool = False
    ) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        if close:
            self.close_connection = True
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_host(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0] not in self.server.allowed_hosts:
            self._send_json(
                HTTPStatus.FORBIDDEN, {"error": "forbidden host"}, close=True
            )
            return False
        return True

    def _check_token(self) -> bool:
        tokens = self.headers.get_all("X-Switchboard-Token") or []
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0], self.server.token):
            self._send_json(
                HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"}, close=True
            )
            return False
        return True

    def _check_post_security(self) -> bool:
        origins = self.headers.get_all("Origin") or []
        if len(origins) != 1 or origins[0] not in self.server.allowed_origins:
            self._send_json(
                HTTPStatus.FORBIDDEN, {"error": "forbidden origin"}, close=True
            )
            return False
        ctypes = self.headers.get_all("Content-Type") or []
        if len(ctypes) != 1:
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type must be application/json"},
                close=True,
            )
            return False
        media_type = ctypes[0].split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type must be application/json"},
                close=True,
            )
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raw = self.rfile.read(MAX_BODY_BYTES + 1)
            if len(raw) > MAX_BODY_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"errors": ["request body too large"]},
                    close=True,
                )
                return None
        else:
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) > 1:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"errors": ["invalid Content-Length"]},
                    close=True,
                )
                return None
            if len(cl_headers) == 0:
                raw = b""
            else:
                try:
                    length = int(cl_headers[0].strip())
                except ValueError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"errors": ["invalid Content-Length"]},
                        close=True,
                    )
                    return None
                if length < 0:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"errors": ["invalid Content-Length"]},
                        close=True,
                    )
                    return None
                if length > MAX_BODY_BYTES:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"errors": ["request body too large"]},
                        close=True,
                    )
                    return None
                raw = self.rfile.read(length)
                if len(raw) > MAX_BODY_BYTES:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"errors": ["request body too large"]},
                        close=True,
                    )
                    return None

        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"errors": ["request body must be valid JSON"]},
            )
            return None
        if not isinstance(parsed, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"errors": ["request body must be a JSON object"]},
            )
            return None
        return parsed

    def do_GET(self) -> None:
        if not self._check_host():
            return
        path = urlsplit(self.path).path
        if path == "/":
            body = self.server.page_bytes
            self.send_response(HTTPStatus.OK)
            self._send_security_headers(csp=True)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/"):
            if not self._check_token():
                return
            self.server.touch_activity()
            if path == "/api/state":
                self._send_json(HTTPStatus.OK, build_state(self.server.home))
                return
            if path == "/api/settings" or path == "/api/heartbeat":
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"}
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._check_host():
            return
        path = urlsplit(self.path).path
        if path == "/":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"}
            )
            return
        if not path.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._check_token():
            return
        self.server.touch_activity()
        if path == "/api/state":
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"}
            )
            return
        if path not in ("/api/settings", "/api/heartbeat"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._check_post_security():
            return
        payload = self._read_json_body()
        if payload is None:
            return

        if path == "/api/heartbeat":
            self.server.record_heartbeat()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if path == "/api/settings":
            expected_revision = payload.get("expected_revision")
            if not _is_int(expected_revision):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"errors": ["expected_revision must be an integer"]},
                )
                return
            if "settings" not in payload:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"errors": ["settings is required"]},
                )
                return
            try:
                stored_settings = owner_settings.load(self.server.home)
                releases = model_releases.load_releases(self.server.home)
                stamped_settings = model_releases.stamp_pins(
                    payload["settings"], stored_settings, releases
                )
                owner_settings.save(
                    self.server.home, stamped_settings, expected_revision
                )
            except owner_settings.SettingsConflict as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": str(exc), "current_revision": exc.actual_revision},
                )
                return
            except owner_settings.SettingsError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"errors": list(exc.errors)},
                )
                return
            except PermissionError as exc:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"errors": [str(exc)]},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "state": build_state(self.server.home)},
            )
            return

    def _reject_other_method(self) -> None:
        if not self._check_host():
            return
        path = urlsplit(self.path).path
        if path.startswith("/api/") and not self._check_token():
            return
        if path in ("/", "/api/state", "/api/settings", "/api/heartbeat"):
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"}
            )
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    do_HEAD = _reject_other_method
    do_PUT = _reject_other_method
    do_DELETE = _reject_other_method
    do_PATCH = _reject_other_method
    do_OPTIONS = _reject_other_method


def make_server(
    home: str | Path | None,
    token: str,
    port: int = 0,
) -> DashboardServer:
    """Create the loopback dashboard HTTP server."""
    return DashboardServer(home, token, port)


def _should_exit(
    now: float,
    started_at: float,
    last_beat: float | None,
) -> bool:
    """Return True when heartbeat liveness has timed out."""
    if last_beat is not None:
        return (now - last_beat) >= HEARTBEAT_TIMEOUT_SECONDS
    return (now - started_at) >= STARTUP_HEARTBEAT_TIMEOUT_SECONDS


def _idle_watchdog(
    server: Any,
    stop_event: threading.Event,
    timeout_seconds: float,
    exit_reason_out: list[str] | None = None,
) -> None:
    while not stop_event.is_set():
        last = getattr(server, "last_api_activity", None)
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            return
        started_at = getattr(server, "started_at", None)
        last_beat = getattr(server, "last_heartbeat", None)
        if last_beat is not None and (not isinstance(last_beat, (int, float)) or isinstance(last_beat, bool)):
            last_beat = None
        now = time.monotonic()
        has_hb = isinstance(started_at, (int, float)) and not isinstance(started_at, bool)
        idle_timed_out = (now - last) >= timeout_seconds
        hb_timed_out = has_hb and _should_exit(now, started_at, last_beat)
        if idle_timed_out or hb_timed_out:
            if exit_reason_out is not None:
                exit_reason_out.append("heartbeat timeout" if hb_timed_out else "idle")
            try:
                server.shutdown()
            except Exception:
                pass
            return
        remaining = timeout_seconds - (now - last)
        if has_hb:
            if last_beat is not None:
                hb_remaining = HEARTBEAT_TIMEOUT_SECONDS - (now - last_beat)
            else:
                hb_remaining = STARTUP_HEARTBEAT_TIMEOUT_SECONDS - (now - started_at)
            remaining = min(remaining, hb_remaining)
        stop_event.wait(min(1.0, remaining))


def _sanitize_log_message(message: str, *, redact: tuple[str, ...] = ()) -> str:
    text = str(message).replace("\r", " ").replace("\n", " ")
    for secret in redact:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = _SENSITIVE_URL_RE.sub("[REDACTED_URL]", text)
    return text.strip()


def _append_launch_log(
    home: str | Path | None,
    message: str,
    *,
    redact: tuple[str, ...] = (),
) -> None:
    """Append one timestamped line to <broker home>/dashboard-launch.log (max 200 lines). Never raises."""
    try:
        resolved_home = owner_settings._resolve_home(home)
        log_path = resolved_home / LAUNCH_LOG_FILE
        log_path.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        safe_msg = _sanitize_log_message(message, redact=redact)
        entry = f"{ts} [pid={os.getpid()}] {safe_msg}"
        try:
            existing = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            existing = []
        lines = [line for line in existing if line]
        lines.append(entry)
        kept = lines[-_LAUNCH_LOG_MAX_LINES:]
        atomic_write_text(log_path, "\n".join(kept) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _write_ready_marker(home: str | Path | None, *, pid: int, port: int) -> None:
    """Atomically write <broker home>/dashboard-ready.json without any token. Never raises."""
    try:
        resolved_home = owner_settings._resolve_home(home)
        ready_path = resolved_home / READY_MARKER_FILE
        payload = {
            "pid": int(pid),
            "port": int(port),
            "started_at": float(time.time()),
        }
        atomic_write_text(ready_path, json.dumps(payload, ensure_ascii=True) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _remove_ready_marker(home: str | Path | None, *, own_pid: int) -> None:
    """Remove <broker home>/dashboard-ready.json only if it still holds own_pid. Never raises."""
    try:
        resolved_home = owner_settings._resolve_home(home)
        ready_path = resolved_home / READY_MARKER_FILE
        try:
            raw = ready_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        data = json.loads(raw)
        if not isinstance(data, dict):
            return
        marker_pid = data.get("pid")
        if isinstance(marker_pid, bool) or not isinstance(marker_pid, int):
            return
        if marker_pid == own_pid:
            try:
                ready_path.unlink()
            except FileNotFoundError:
                pass
    except Exception:  # noqa: BLE001
        pass


def _hide_own_console_window() -> None:
    """Hide this process's console window best-effort (used by hidden launch)."""
    if os.name != "nt":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None, home: str | Path | None = None) -> int:
    """CLI entry point for `agent-switchboard dashboard`."""
    parser = argparse.ArgumentParser(
        prog="agent-switchboard dashboard",
        description="Open the local owner settings dashboard",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="loopback port to bind (default: 0 for random)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="print the dashboard URL without opening a browser",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.port < 0 or args.port > 65535:
        parser.error("--port must be between 0 and 65535")

    if os.environ.get("AGENT_BROKER_CHILD") == "1":
        _append_launch_log(home, "guard refused: AGENT_BROKER_CHILD=1")
        print(
            "dashboard needs an interactive terminal; run it yourself",
            file=sys.stderr,
        )
        return 2
    from owner_rules import stdin_is_console

    if not stdin_is_console():
        _append_launch_log(home, "guard refused: stdin_is_console=False")
        print(
            "dashboard needs an interactive terminal; run it yourself",
            file=sys.stderr,
        )
        return 2

    if os.environ.get("AGENT_BROKER_DASHBOARD_HIDDEN") == "1":
        _hide_own_console_window()

    token = secrets.token_urlsafe(32)
    try:
        server = make_server(home, token, args.port)
    except Exception as exc:
        _append_launch_log(home, f"server start error: {type(exc).__name__}", redact=(token,))
        raise
    _start_codex_discovery()
    bound_port = server.server_address[1]
    _append_launch_log(home, f"server listening (port={bound_port})", redact=(token,))
    url = f"http://127.0.0.1:{bound_port}/#t={token}"
    print(url, flush=True)
    if not args.no_browser:
        try:
            opened = webbrowser.open(url)
        except Exception as exc:
            _append_launch_log(
                home,
                f"browser open error: {type(exc).__name__}",
                redact=(token, url),
            )
        else:
            if opened is False:
                _append_launch_log(
                    home,
                    "browser open error: webbrowser.open returned False",
                    redact=(token, url),
                )
            else:
                _append_launch_log(home, "browser open ok", redact=(token, url))
    else:
        _append_launch_log(home, "browser open skipped (--no-browser)", redact=(token, url))

    _write_ready_marker(home, pid=os.getpid(), port=bound_port)

    stop_event = threading.Event()
    watchdog_reason: list[str] = []
    watchdog = threading.Thread(
        target=_idle_watchdog,
        args=(server, stop_event, IDLE_TIMEOUT_SECONDS, watchdog_reason),
        daemon=True,
    )
    watchdog.start()
    exit_reason: str | None = None
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        exit_reason = "interrupt"
    except Exception as exc:
        exit_reason = f"error ({type(exc).__name__})"
        raise
    finally:
        stop_event.set()
        server.server_close()
        watchdog.join(timeout=1.0)
        if exit_reason is None:
            exit_reason = watchdog_reason[0] if watchdog_reason else "stopped"
        _remove_ready_marker(home, own_pid=os.getpid())
        _append_launch_log(home, f"exit ({exit_reason})", redact=(token, url))
    return 0


def settings_main(argv: list[str] | None = None, home: str | Path | None = None) -> int:
    """CLI entry point for `agent-switchboard settings`."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args == ["show"]:
        data = owner_settings.load(home)
        if data is None:
            print("not configured")
        else:
            print(json.dumps(data, indent=2, ensure_ascii=True))
        return 0
    print("change settings in the dashboard", file=sys.stderr)
    return 2
