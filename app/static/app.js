/* Upload, poll, render. No dependencies, no external requests. */

(() => {
  "use strict";

  const dropzone = document.getElementById("dropzone");
  const picker = document.getElementById("picker");
  const browse = document.getElementById("browse");
  const splitBox = document.getElementById("split");
  const jobsEl = document.getElementById("jobs");
  const alertEl = document.getElementById("alert");
  const template = document.getElementById("job-template");

  const POLL_MS = 800;
  const TERMINAL = new Set(["done", "error", "cancelled"]);
  const cards = new Map(); // job id -> { root, timer, expiryTimer }

  let maxUploadBytes = 500 * 1024 * 1024;

  /* --- helpers ------------------------------------------------------ */

  function showAlert(message) {
    alertEl.textContent = message;
    alertEl.hidden = false;
    clearTimeout(showAlert.timer);
    showAlert.timer = setTimeout(() => { alertEl.hidden = true; }, 9000);
  }

  function humanSize(bytes) {
    if (bytes >= 1024 * 1024 * 1024) {
      return (bytes / 1024 / 1024 / 1024).toFixed(1) + " GB";
    }
    return Math.max(1, Math.round(bytes / 1024 / 1024)) + " MB";
  }

  function humanDuration(seconds) {
    if (!seconds) return null;
    const total = Math.round(seconds);
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    return mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
  }

  function copyText(text) {
    // navigator.clipboard only exists in a secure context, which plain HTTP
    // on a LAN address is not. Fall back to the old selection trick there.
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise((resolve, reject) => {
      const scratch = document.createElement("textarea");
      scratch.value = text;
      scratch.setAttribute("readonly", "");
      scratch.style.position = "fixed";
      scratch.style.opacity = "0";
      document.body.appendChild(scratch);
      scratch.select();
      try {
        document.execCommand("copy") ? resolve() : reject(new Error("denied"));
      } catch (err) {
        reject(err);
      } finally {
        document.body.removeChild(scratch);
      }
    });
  }

  async function readError(response, fallback) {
    try {
      const body = await response.json();
      return body.detail || fallback;
    } catch {
      return fallback;
    }
  }

  /* --- upload ------------------------------------------------------- */

  async function upload(file) {
    if (file.size > maxUploadBytes) {
      showAlert(`"${file.name}" is ${humanSize(file.size)} — over the ` +
                `${humanSize(maxUploadBytes)} limit.`);
      return;
    }

    const body = new FormData();
    body.append("file", file);
    body.append("speaker_split", splitBox.checked ? "true" : "false");

    let response;
    try {
      response = await fetch("/api/jobs", { method: "POST", body });
    } catch {
      showAlert("Could not reach the server. Is the service still running?");
      return;
    }

    if (!response.ok) {
      showAlert(await readError(response, `Upload of "${file.name}" failed.`));
      return;
    }

    const { id } = await response.json();
    addCard(id, file);
    poll(id);
  }

  async function uploadAll(files) {
    // Sequential: a queued job is cheap, but overlapping multi-hundred-MB
    // uploads just make every one of them slower.
    for (const file of files) {
      await upload(file);
    }
  }

  /* --- card lifecycle ----------------------------------------------- */

  function addCard(id, file) {
    const root = template.content.firstElementChild.cloneNode(true);
    root.dataset.id = id;
    root.querySelector(".job-name").textContent = file.name;
    root.querySelector(".job-meta").textContent = humanSize(file.size);

    root.querySelector(".job-delete")
        .addEventListener("click", () => destroy(id));

    const timestampToggle = root.querySelector(".ts");
    timestampToggle.addEventListener("change", () => loadTranscript(id));

    root.querySelector(".copy").addEventListener("click", (event) => {
      const text = root.querySelector(".transcript").textContent;
      copyText(text).then(() => {
        const button = event.currentTarget;
        button.textContent = "Copied";
        setTimeout(() => { button.textContent = "Copy transcript"; }, 1600);
      }).catch(() => showAlert("Clipboard blocked — select the text instead."));
    });

    ["txt", "srt", "vtt", "json"].forEach((fmt, index) => {
      const link = root.querySelectorAll(".download")[index];
      link.href = `/api/jobs/${id}/transcript?fmt=${fmt}&download=true`;
      link.textContent = "." + fmt;
    });

    jobsEl.prepend(root);
    cards.set(id, { root, timer: null, expiryTimer: null });
  }

  function poll(id) {
    const entry = cards.get(id);
    if (!entry) return;
    entry.timer = setTimeout(async () => {
      let response;
      try {
        response = await fetch(`/api/jobs/${id}`, { cache: "no-store" });
      } catch {
        poll(id);
        return;
      }
      if (response.status === 404) {
        removeCard(id);
        return;
      }
      if (!response.ok) {
        poll(id);
        return;
      }
      const state = await response.json();
      render(id, state);
      if (!TERMINAL.has(state.status)) {
        poll(id);
      }
    }, POLL_MS);
  }

  function render(id, state) {
    const entry = cards.get(id);
    if (!entry) return;
    const { root } = entry;
    root.dataset.status = state.status;

    const meta = [];
    const duration = humanDuration(state.duration);
    if (duration) meta.push(duration + " of audio");
    if (state.channels) {
      meta.push(state.channels === 2 ? "stereo" : `${state.channels}ch`);
    }
    if (state.speaker_split) meta.push("split by speaker");
    if (state.language) meta.push(state.language);
    if (meta.length) root.querySelector(".job-meta").textContent = meta.join(" · ");

    root.querySelector(".fill").style.width =
      Math.round(state.progress * 100) + "%";

    let stage = state.stage;
    if (state.status === "queued" && state.queue_position) {
      stage = state.queue_position === 1
        ? "Next in the queue"
        : `Waiting — position ${state.queue_position} in the queue`;
    }
    root.querySelector(".stage-text").textContent = stage;
    root.querySelector(".stage-pct").textContent =
      state.status === "processing"
        ? Math.round(state.progress * 100) + "%"
        : "";

    const errorEl = root.querySelector(".job-error");
    if (state.status === "error") {
      errorEl.textContent = state.error || "Transcription failed.";
      errorEl.hidden = false;
    }

    if (state.status === "cancelled") {
      removeCard(id);
      return;
    }

    if (state.status === "done") {
      root.querySelector(".job-result").hidden = false;
      if (!root.dataset.loaded) {
        root.dataset.loaded = "1";
        loadTranscript(id);
        startExpiryCountdown(id, state.expires_in);
      }
      const elapsed = humanDuration(state.elapsed);
      if (elapsed) {
        root.querySelector(".job-meta").textContent += ` · transcribed in ${elapsed}`;
      }
    }
  }

  async function loadTranscript(id) {
    const entry = cards.get(id);
    if (!entry) return;
    const { root } = entry;
    const withTimestamps = root.querySelector(".ts").checked;
    const url = `/api/jobs/${id}/transcript?fmt=txt&timestamps=${withTimestamps}`;

    let response;
    try {
      response = await fetch(url, { cache: "no-store" });
    } catch {
      return;
    }
    if (response.status === 404) {
      removeCard(id);
      return;
    }
    if (!response.ok) return;

    const text = await response.text();
    root.querySelector(".transcript").textContent =
      text.trim() || "(no speech detected in this recording)";
  }

  function startExpiryCountdown(id, seconds) {
    const entry = cards.get(id);
    if (!entry || seconds == null) return;
    let remaining = seconds;
    const label = entry.root.querySelector(".expiry");

    const tick = () => {
      if (remaining <= 0) {
        removeCard(id);
        return;
      }
      const mins = Math.floor(remaining / 60);
      const secs = remaining % 60;
      label.textContent = mins > 0
        ? `Audio already deleted. This transcript is erased in ${mins}m ${secs}s.`
        : `Audio already deleted. This transcript is erased in ${secs}s.`;
      remaining -= 1;
      entry.expiryTimer = setTimeout(tick, 1000);
    };
    tick();
  }

  async function destroy(id) {
    try {
      await fetch(`/api/jobs/${id}`, { method: "DELETE" });
    } catch {
      /* removing the card locally is still the right outcome */
    }
    removeCard(id);
  }

  function removeCard(id) {
    const entry = cards.get(id);
    if (!entry) return;
    clearTimeout(entry.timer);
    clearTimeout(entry.expiryTimer);
    entry.root.remove();
    cards.delete(id);
  }

  /* --- wiring ------------------------------------------------------- */

  browse.addEventListener("click", (event) => {
    event.stopPropagation();
    picker.click();
  });

  dropzone.addEventListener("click", () => picker.click());

  dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      picker.click();
    }
  });

  picker.addEventListener("change", () => {
    uploadAll([...picker.files]);
    picker.value = "";
  });

  ["dragenter", "dragover"].forEach((type) => {
    dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.add("dragging");
    });
  });

  ["dragleave", "drop"].forEach((type) => {
    dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.remove("dragging");
    });
  });

  dropzone.addEventListener("drop", (event) => {
    const files = [...(event.dataTransfer?.files || [])];
    if (files.length) uploadAll(files);
  });

  // Stop a stray drop elsewhere on the page from navigating away.
  window.addEventListener("dragover", (event) => event.preventDefault());
  window.addEventListener("drop", (event) => event.preventDefault());

  fetch("/api/health").then((response) => response.json()).then((health) => {
    maxUploadBytes = health.max_upload_mb * 1024 * 1024;
    document.getElementById("maxmb").textContent = health.max_upload_mb;
    document.getElementById("ttl").textContent = health.retention_minutes;
    document.getElementById("modelinfo").textContent =
      `engine: faster-whisper · model: ${health.model} · ` +
      `${health.device}/${health.compute_type} · ${health.cpu_threads} threads` +
      ` · nothing written to disk`;
  }).catch(() => {
    document.getElementById("modelinfo").textContent =
      "engine details unavailable";
  });
})();
